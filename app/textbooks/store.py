import logging
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from app.deletion import _remember_to_erase, erase_pending
from app.errors import Invalid, NotFound
from app.validation import (
    AUTHORS_MAX,
    CHAPTER_NUMBER_MAX,
    EDITION_MAX,
    TITLE_MAX,
    clean_book_kind,
    clean_isbn,
    clean_optional_text,
    clean_publish_year,
    clean_text,
)

log = logging.getLogger("teacher.textbooks")


def add_textbook(
    conn: sqlite3.Connection,
    subject_id: int,
    title: str,
    authors: str | None = None,
    edition: str | None = None,
    year: int | None = None,
    kind: str = "textbook",
    isbn: str | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO textbook (subject_id, title, authors, edition, year, kind, isbn)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            subject_id,
            clean_text(title, field="Название", max_length=TITLE_MAX),
            clean_optional_text(authors, field="Авторы", max_length=AUTHORS_MAX),
            clean_optional_text(edition, field="Редакция", max_length=EDITION_MAX),
            clean_publish_year(year),
            clean_book_kind(kind),
            clean_isbn(isbn),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def update_textbook(
    conn: sqlite3.Connection,
    textbook_id: int,
    title: str,
    authors: str | None,
    edition: str | None,
    year: int | None,
    isbn: str | None = None,
) -> None:
    """Редакция правится наравне с названием: не та редакция — не те номера задач.

    ISBN — тем более: он единственный различает вёрстки одного и того же
    учебника, у которых расходится нумерация задач.
    """
    fields = (
        clean_text(title, field="Название", max_length=TITLE_MAX),
        clean_optional_text(authors, field="Авторы", max_length=AUTHORS_MAX),
        clean_optional_text(edition, field="Редакция", max_length=EDITION_MAX),
        clean_publish_year(year), clean_isbn(isbn),
    )
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute("SELECT title, authors, edition, year, isbn FROM textbook WHERE id = ?", (textbook_id,)).fetchone()
        if previous is None:
            raise NotFound("Такого учебника нет.")
        conn.execute(
            "UPDATE textbook SET title = ?, authors = ?, edition = ?, year = ?, isbn = ? WHERE id = ?",
            (*fields, textbook_id),
        )
        if tuple(previous) != fields:
            conn.execute(
                "UPDATE textbook SET outline_needs_review = 1 WHERE id = ?"
                " AND EXISTS (SELECT 1 FROM chapter WHERE textbook_id = ?)",
                (textbook_id, textbook_id),
            )


# Насколько лист файла может отстоять от печатной страницы. Обложка, титул,
# выходные данные — это единицы страниц; двести — заведомо описка, а не книга.
PAGE_OFFSET_MIN = -50
PAGE_OFFSET_MAX = 200


def identity_of(book: sqlite3.Row) -> str:
    """Как выглядит издание: название, авторы, редакция, ISBN и сам файл.

    По этой подписи видно, что учебник сменили после того, как к нему
    подтвердили тетрадь. Подпись, а не дата: правка даты не меняет, а вот
    другой ISBN — это другая вёрстка с другой нумерацией задач.

    Файл входит в подпись наравне с ISBN, и это не педантизм: у книги можно
    заменить PDF, не тронув ни одного текстового поля, — подтверждение тетради
    оставалось свежим, хотя относилось к другому изданию учебника. Путь
    уникален на каждую загрузку (метка времени плюс случайный хвост), поэтому
    любая замена файла отмечает подтверждение устаревшим.
    """
    return " | ".join(
        (book[field] or "").strip()
        for field in ("title", "authors", "edition", "isbn", "file_path")
    )


def outline_identity_of(book: sqlite3.Row) -> str:
    """Подтверждение оглавления относится к показанным файлу и описанию книги."""
    return f"{book['year'] or ''} | {identity_of(book)}"


def confirm_companion(
    conn: sqlite3.Connection, book_id: int, textbook_id: int, source: str | None
) -> None:
    """Записать: эта тетрадь подтверждена родителем к этому учебнику."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        parent = conn.execute(
            "SELECT * FROM textbook WHERE id = ?", (textbook_id,)
        ).fetchone()
        if parent is None:
            raise NotFound("Такого учебника нет.")
        if parent["id"] == book_id:
            raise Invalid("Книга не может быть спутником самой себя.")
        updated = conn.execute(
            "UPDATE textbook SET companion_of = ?, companion_source = ?,"
            " companion_stamp = ? WHERE id = ?",
            (textbook_id, source, identity_of(parent), book_id),
        )
        if updated.rowcount != 1:
            raise NotFound("Такой книги нет.")


def companion_state(conn: sqlite3.Connection, book: sqlite3.Row) -> dict | None:
    """К какому учебнику подтверждена книга и не устарело ли подтверждение.

    `None` — подтверждения нет вовсе (так у всех книг, заведённых до того, как
    связь стали записывать).
    """
    if not book["companion_of"]:
        return None
    parent = conn.execute(
        "SELECT * FROM textbook WHERE id = ?", (book["companion_of"],)
    ).fetchone()
    if parent is None:
        return {"title": None, "stale": True, "source": book["companion_source"]}
    return {
        "title": parent["title"],
        "book_id": parent["id"],
        "source": book["companion_source"],
        # Учебник сменили или уточнили — подтверждение относилось к другому
        # изданию. Тетрадь остаётся: это повод посмотреть, а не потерять книгу.
        "stale": identity_of(parent) != (book["companion_stamp"] or ""),
    }


def set_page_offset(
    conn: sqlite3.Connection, textbook_id: int, page_offset: int
) -> None:
    """Разница между листом файла и страницей, напечатанной в книге.

    Ребёнок пишет «с. 14», имея в виду номер в углу листа, а `book_page`
    считает листы PDF с обложки. У сканов это разные числа, и помощник получал
    соседнюю страницу с чужими упражнениями. Границы узкие: это поправка на
    обложку и титулы, а не произвольное число.

    Вместе со смещением записывается файл, НА КОТОРОМ его проверили: число
    измерено по конкретной вёрстке, а после замены PDF число титульных листов
    бывает другим. Само смещение при замене не сбрасывается — часто оно то же,
    и обнулять проверенную работу родителя незачем, — но проверенным для нового
    файла оно больше не считается (`offset_checked`).
    """
    try:
        shift = int(page_offset)
    except (TypeError, ValueError):
        raise Invalid("Смещение страниц — целое число.") from None
    if not PAGE_OFFSET_MIN <= shift <= PAGE_OFFSET_MAX:
        raise Invalid(
            f"Смещение страниц — от {PAGE_OFFSET_MIN} до {PAGE_OFFSET_MAX}."
        )
    updated = conn.execute(
        "UPDATE textbook SET page_offset = ?, page_offset_for = file_path WHERE id = ?",
        (shift, textbook_id),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такой книги нет.")


def offset_needs_recheck(book: sqlite3.Row) -> bool:
    """Смещение подтверждали, но на ДРУГОМ файле — книгу переложили под записью.

    Именно «на другом», а не «не подтверждали»: у только что приложенного файла
    смещение и раньше было непроверенной нулёвкой, и объявлять это новостью на
    каждой заведённой книге значит поднимать тревогу на пустом месте. А вот
    подтверждение, сделанное по прежней вёрстке, — настоящий повод посмотреть:
    титульных листов у другого издания бывает другое число.
    """
    if not book["file_path"] or not book["page_offset_for"]:
        return False
    return book["page_offset_for"] != book["file_path"]


def list_textbooks(
    conn: sqlite3.Connection, subject_id: int, kind: str | None = None
) -> list[sqlite3.Row]:
    """Книги предмета. `kind=None` — все: поиску, удалению и выгрузке вид безразличен."""
    if kind is None:
        return list(
            conn.execute(
                "SELECT * FROM textbook WHERE subject_id = ? ORDER BY title", (subject_id,)
            )
        )
    return list(
        conn.execute(
            "SELECT * FROM textbook WHERE subject_id = ? AND kind = ? ORDER BY title",
            (subject_id, clean_book_kind(kind)),
        )
    )


def add_chapter(
    conn: sqlite3.Connection,
    textbook_id: int,
    title: str,
    number: str | None = None,
    parent_id: int | None = None,
    page_from: int | None = None,
    page_to: int | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO chapter (textbook_id, parent_id, number, title, page_from, page_to)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            textbook_id,
            parent_id,
            clean_optional_text(number, field="Номер", max_length=CHAPTER_NUMBER_MAX),
            clean_text(title, field="Название главы", max_length=TITLE_MAX),
            page_from,
            page_to,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def list_chapters(conn: sqlite3.Connection, textbook_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM chapter WHERE textbook_id = ? ORDER BY id", (textbook_id,)
        )
    )


def update_chapter(
    conn: sqlite3.Connection, chapter_id: int, title: str, number: str | None
) -> None:
    updated = conn.execute(
        "UPDATE chapter SET title = ?, number = ? WHERE id = ?",
        (
            clean_text(title, field="Название главы", max_length=TITLE_MAX),
            clean_optional_text(number, field="Номер", max_length=CHAPTER_NUMBER_MAX),
            chapter_id,
        ),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такой главы нет.")


def set_current_chapter(
    conn: sqlite3.Connection, textbook_id: int | None, chapter_id: int
) -> int:
    """Отметить главу текущей. Возвращает учебник, в котором она отмечена.

    Принадлежность проверяется ДО изменения. Прежний порядок был обратным:
    сначала снимался флаг со всего учебника, потом шёл `UPDATE ... WHERE id = ?
    AND textbook_id = ?` без проверки `rowcount`. Для главы из другой книги
    транзакция успешно фиксировала состояние «текущей главы нет вовсе» —
    верная отметка молча стиралась ошибочной парой идентификаторов.

    `textbook_id = None` означает «взять учебник из самой главы»: интерфейс
    выбирает главу списком, и пара идентификаторов там не может разойтись.
    """
    chapter = conn.execute(
        "SELECT textbook_id FROM chapter WHERE id = ?", (chapter_id,)
    ).fetchone()
    if chapter is None:
        raise NotFound("Такой главы нет.")
    if textbook_id is not None and textbook_id != chapter["textbook_id"]:
        raise Invalid("Эта глава относится к другому учебнику.")

    owner = int(chapter["textbook_id"])
    with conn:
        conn.execute("UPDATE chapter SET is_current = 0 WHERE textbook_id = ?", (owner,))
        marked = conn.execute(
            "UPDATE chapter SET is_current = 1 WHERE id = ?", (chapter_id,)
        )
        if marked.rowcount != 1:  # pragma: no cover — глава проверена выше
            raise NotFound("Такой главы нет.")
    return owner


def clear_current_chapter(conn: sqlite3.Connection, textbook_id: int) -> None:
    """Снять отметку текущей главы в учебнике.

    Летом и между темами верного ответа на «что проходим сейчас» нет, а отметка
    висела до тех пор, пока её не перебьют другой главой: снять её было нечем.
    """
    conn.execute("UPDATE chapter SET is_current = 0 WHERE textbook_id = ?", (textbook_id,))
    conn.commit()


def get_current_chapter(
    conn: sqlite3.Connection, textbook_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT ch.* FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
        " WHERE ch.textbook_id = ? AND ch.is_current = 1 AND b.outline_needs_review = 0", (textbook_id,)
    ).fetchone()


def import_outline(
    conn: sqlite3.Connection, textbook_id: int, outline: list[tuple[str | None, str]]
) -> int:
    """Оглавление списком «номер, название». Возвращает число заведённых глав.

    Отдельно от разбора PDF: у школьных учебников оглавление лежит в открытом
    доступе, а сам файл — нет. Структура глав нужна и без текста: по ней
    родитель отмечает, что проходят сейчас, а помощник понимает, какая тема
    у ребёнка на этой неделе.

    Повторный ввоз ничего не дублирует — главы сверяются по паре «номер и
    название», а не по одному названию: «Повторение» стоит в учебнике и после
    первой главы, и после десятой, и вторая такая глава молча пропадала.
    """
    have = {
        (row["number"], row["title"]) for row in list_chapters(conn, textbook_id)
    }
    added = 0
    with conn:
        for number, title in outline:
            clean = clean_text(title, field="Название главы", max_length=TITLE_MAX)
            mark = clean_optional_text(number, field="Номер", max_length=CHAPTER_NUMBER_MAX)
            if (mark, clean) in have:
                continue
            have.add((mark, clean))
            conn.execute(
                "INSERT INTO chapter (textbook_id, number, title) VALUES (?, ?, ?)",
                (textbook_id, mark, clean),
            )
            added += 1
    return added


# Копия PDF на шару ждётся не дольше этого срока. Здоровая CIFS пишет ~95 МБ/с
# (замер 2026-08-03), и учебник в двести мегабайт ложится за пару секунд;
# 10 МБ/с в расчёте — десятикратный запас, постоянная часть — на открытие файла.
COPY_DEADLINE_BASE = 10.0
COPY_BYTES_PER_SECOND = 10 * 1024 * 1024


def attach_file(
    conn: sqlite3.Connection,
    textbook_id: int,
    source: Path,
    files_root: Path,
    moment: datetime,
) -> Path:
    """Положить файл учебника на шару и запомнить путь.

    Имя файла собирается из идентификатора, а не из присланного: имя из формы
    приходит от браузера и может содержать что угодно, включая `../`. Сам файл
    лежит на шаре (`TEACHER_FILES_ROOT`), а не в базе: PDF учебника — десятки
    мегабайт, и SQLite для этого не место.

    Имя уникально в пределах секунды И попытки: к метке времени добавляется
    случайный хвост. Одной секунды не хватало — два нажатия подряд писали в
    один и тот же путь, и второе затирало файл, на который уже сослалась первая
    запись.

    Замена файла — это ДРУГАЯ книга под той же записью, поэтому всё, что
    измерено по прежнему файлу, перестаёт считаться верным: страницы, тексты
    глав, счётчик прочитанного, извлечённые разбором главы и проверка
    смещения. Прежде снимался только текст, и новый одностраничный PDF поверх
    распознанного объявлялся готовым, не прочитав ни страницы, — на экране
    исправная книга, а внутри чужое издание с другой нумерацией задач.

    Оглавление остаётся не всё, а ВВЕДЁННОЕ РУКАМИ: номера и названия глав,
    набранные человеком, верны для любого издания, а извлечённые из старого
    PDF — ровно наоборот, это его вёрстка. Различает их `chapter.from_file`;
    прежде их не различал никто, и утверждение «верны для любого издания»
    относилось и к тем, и к другим. Подробности — в `_forget_derived_text`.

    Копия на шару идёт через `with_deadline`: недоступная CIFS висит
    бесконечно, а это запросный путь родителя. Дедлайн прекращает ожидание, но
    не поток, поэтому недописанная копия сразу уходит в очередь стирания — как
    у `keep_original`. Книга при этом остаётся с прежним файлом.
    """
    from app.health import with_deadline
    from app.textbooks.pdf import NotAPdf, verify_pdf

    book = conn.execute(
        "SELECT file_path FROM textbook WHERE id = ?", (textbook_id,)
    ).fetchone()
    if book is None:
        raise NotFound("Такого учебника нет.")

    # Файл проверяется в staging, ДО того как он заменит прежний. Иначе
    # повреждённый PDF уносил с собой работающую книгу: путь менялся, старый
    # файл стирался, а разбор падал уже после этого.
    try:
        pages = verify_pdf(source)
    except NotAPdf as error:
        raise Invalid(f"Этот файл приложить нельзя: {error}.") from None

    target_dir = files_root / "textbooks"
    stamp = moment.strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"{textbook_id}-{stamp}-{uuid4().hex[:8]}.pdf"

    def copy() -> Path:
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return target

    deadline = COPY_DEADLINE_BASE + source.stat().st_size / COPY_BYTES_PER_SECOND
    if with_deadline(f"attach-{target.name}", copy, None, timeout=deadline) is None:
        with conn:
            _remember_to_erase(conn, [str(target)], moment)
        erase_pending(conn, moment)
        raise Invalid(
            "Файл не удалось положить в хранилище: шара недоступна или не ответила"
            " вовремя. Прежний файл книги на месте — попробуйте позже."
        )

    # Число страниц известно уже здесь — `verify_pdf` его посчитал. Прежде оно
    # записывалось только удавшимся разбором, и у скана, который разобрать
    # нельзя, экран молчал о размере книги: прикинуть, сколько займёт
    # распознавание (секунды на страницу), было не по чему.
    with conn:
        conn.execute(
            "UPDATE textbook SET file_path = ?, parse_status = 'pending',"
            " parse_error = NULL, page_count = ?, pages_read = 0 WHERE id = ?",
            (str(target), pages, textbook_id),
        )
        _forget_derived_text(conn, textbook_id, needs_review=bool(book["file_path"]))
    # Прежний файл стирается только тогда, когда на него не осталось ссылок:
    # книга, продолженная в следующем году, — это вторая запись с ТЕМ ЖЕ путём,
    # и безусловное удаление оставляло её со ссылкой на несуществующий PDF.
    # Ровно та же проверка стоит при удалении записей (`app/deletion.py`), а
    # при замене её не было. Стирается после записи нового пути — не раньше,
    # иначе неудачное копирование оставляло бы книгу без файла вовсе.
    if book["file_path"] and book["file_path"] != str(target):
        shared = conn.execute(
            "SELECT 1 FROM textbook WHERE file_path = ? AND id <> ?",
            (book["file_path"], textbook_id),
        ).fetchone()
        if shared is None:
            _remember_to_erase(conn, [book["file_path"]], moment)
            conn.commit()
            erase_pending(conn, moment)
    return target


def _forget_derived_text(conn: sqlite3.Connection, textbook_id: int, *, needs_review: bool = True) -> None:
    """Снять с книги всё, что вычислено из прежнего файла.

    Текст главы, границы страниц и сами страницы принадлежат конкретному
    файлу — уходят все. Индекс полнотекстового поиска обновляется вместе с
    `chapter.text`: он на нём и построен.

    Главы, заведённые разбором PDF (`from_file = 1`), — тоже принадлежность
    прежнего издания, и после замены файла они описывают не ту книгу. Поэтому
    уходят и они, но только те, на которые больше ничто не ссылается:
    история занятий остаётся читаемой. Глава, отмеченная текущей, с задачей,
    темой, тестом, вложенной главой или закладкой чтения, сохраняется — новый
    разбор дополнит её текстом, если такая глава есть и в новом издании
    (`_store_pieces` сверяет по паре «номер и название»).

    Ручные главы сохраняются ради истории. Их применимость к новой редакции
    родитель подтверждает после сверки номеров, названий и текущей отметки.
    """
    conn.execute("DELETE FROM book_page WHERE textbook_id = ?", (textbook_id,))
    conn.execute(
        "DELETE FROM chapter WHERE textbook_id = ? AND from_file = 1 AND is_current = 0"
        " AND NOT EXISTS (SELECT 1 FROM task WHERE chapter_id = chapter.id)"
        " AND NOT EXISTS (SELECT 1 FROM topic WHERE chapter_id = chapter.id)"
        " AND NOT EXISTS (SELECT 1 FROM quiz WHERE chapter_id = chapter.id)"
        " AND NOT EXISTS (SELECT 1 FROM chapter sub WHERE sub.parent_id = chapter.id)"
        " AND NOT EXISTS (SELECT 1 FROM textbook b WHERE b.last_chapter_id = chapter.id)",
        (textbook_id,),
    )
    conn.execute(
        "UPDATE chapter SET text = NULL, page_from = NULL, page_to = NULL"
        " WHERE textbook_id = ?",
        (textbook_id,),
    )
    if needs_review:
        conn.execute(
            "UPDATE textbook SET outline_needs_review = 1 WHERE id = ?"
            " AND EXISTS (SELECT 1 FROM chapter WHERE textbook_id = ?)",
            (textbook_id, textbook_id),
        )


def parse_file(
    conn: sqlite3.Connection, textbook_id: int, moment: datetime, *, source: Path
) -> int:
    """Разобрать приложенный PDF на главы с текстом. Возвращает число глав.

    Статус разбора хранится в `textbook.parse_status`, чтобы родитель на экране
    видел разницу между «файла нет», «разбираем», «готово» и «не вышло»: скан
    без текстового слоя выглядит для загрузки точно так же, как обычный PDF, и
    без явного статуса выглядел бы как молча пустой учебник.

    `source` — локальная копия того же файла, которую только что приложил
    `attach_file`. Прежде разбор читал PDF заново с шары, и без дедлайна:
    двести мегабайт по CIFS, которая при недоступности висит бесконечно, — в
    запросном пути родителя, хотя тот же файл ещё лежал на локальном диске.
    """
    from app.textbooks.pdf import NoTextLayer, read_pages, split_into_chapters

    book = conn.execute(
        "SELECT file_path FROM textbook WHERE id = ?", (textbook_id,)
    ).fetchone()
    if book is None:
        raise NotFound("Такого учебника нет.")
    if not book["file_path"]:
        raise Invalid("К учебнику не приложен файл.")

    try:
        pages = read_pages(source)
        pieces = split_into_chapters(pages)
    except NoTextLayer:
        _mark_failed(conn, textbook_id, "scan")
        raise Invalid(
            "В этом файле нет текстового слоя — это скан страниц. Разобрать его"
            " можно распознаванием: `python -m app.textbooks.ocr --textbook N`."
        ) from None
    except Exception as error:
        # Структурная ошибка разборщика — это состояние файла, а не сервиса:
        # наружу уходит 400 с честным статусом, а не пятисотка. Но сюда же
        # попадает и ошибка в нашем `split_into_chapters` — её место остаётся
        # в журнале, иначе баг сервиса не отличить от битого PDF.
        log.warning("разбор учебника %d не удался", textbook_id, exc_info=True)
        _mark_failed(conn, textbook_id, "broken")
        raise Invalid(
            f"Файл не разбирается ({type(error).__name__}) — похоже, он повреждён."
        ) from None

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _store_pieces(conn, textbook_id, pieces)
        _store_pages(conn, textbook_id, pages, moment)
        conn.execute(
            "UPDATE textbook SET parse_status = 'done', parse_error = NULL,"
            " page_count = ?, pages_read = ? WHERE id = ?",
            (len(pages), len(pages), textbook_id),
        )
    return len(pieces)


def _store_pages(
    conn: sqlite3.Connection, textbook_id: int, pages: list[str], moment: datetime
) -> None:
    """Постраничный текст обычного PDF — в ту же таблицу, что и распознанный.

    `book_page` наполняло только распознавание, и обычный PDF с текстовым слоем
    получал статус `done`, а «тетрадь, с. 14» возвращала `None`: страницы не
    было ни одной. Между тем берётся текст оттуда одинаково, каким бы способом
    книга ни разбиралась, — иначе жизненный цикл у страницы зависит от того,
    был ли у файла текстовый слой.

    Транзакцией владеет вызывающий код: страницы, главы и статус меняются вместе.
    """
    stamp = moment.isoformat()
    for number, text in enumerate(pages, start=1):
        conn.execute(
            "INSERT OR REPLACE INTO book_page (textbook_id, number, text, read_at)"
            " VALUES (?, ?, ?, ?)",
            (textbook_id, number, text, stamp),
        )


# Почему разбор не удался. Ограниченный список кодов, а не текст ошибки:
# экран объясняет каждый своими словами, а Python-исключение ребёнку и
# родителю не говорит ничего. Прежде код был один — `failed`, — и интерфейс
# все четыре причины подписывал «скан без текста»: родитель не понимал, поможет
# ли повтор, другой файл или починка модели.
PARSE_ERRORS = {
    "scan": "в файле нет текстового слоя — это скан страниц",
    "broken": "файл не читается — похоже, он повреждён",
    "model": "модель распознавания не ответила",
    "interrupted": "распознавание прервалось на середине",
}


def _mark_failed(conn: sqlite3.Connection, textbook_id: int, reason: str) -> None:
    conn.execute(
        "UPDATE textbook SET parse_status = 'failed', parse_error = ? WHERE id = ?",
        (reason, textbook_id),
    )
    conn.commit()


def _store_pieces(conn: sqlite3.Connection, textbook_id: int, pieces: list) -> None:
    """Разложить разобранные куски по главам книги.

    Главы сверяются по паре «номер и название», как и ввоз оглавления. По
    одному названию «Повторение» после первой главы и после десятой считались
    одной главой: первая оставалась без текста, вторая получала оба фрагмента
    подряд и сохраняла только последний.

    Транзакцией владеет вызывающий код, который записывает и статус разбора.
    """
    have = {
        (row["number"], row["title"]): row["id"]
        for row in list_chapters(conn, textbook_id)
    }
    for piece in pieces:
        title = piece.title[:TITLE_MAX]
        found = have.get((piece.number, title))
        if found is not None:
            # Глава уже заведена руками — дополняем её текстом, а не плодим двойник.
            conn.execute(
                "UPDATE chapter SET text = ?, page_from = ?, page_to = ? WHERE id = ?",
                (piece.text, piece.page_from, piece.page_to, found),
            )
            continue
        # `from_file = 1` — эту главу завёл разбор, а не человек. При
        # замене файла такие главы уходят вместе с его текстом: их номера
        # и названия принадлежат прежней вёрстке, а не «любому изданию».
        fresh = conn.execute(
            "INSERT INTO chapter (textbook_id, number, title, text, page_from,"
            " page_to, from_file) VALUES (?, ?, ?, ?, ?, ?, 1)",
            (
                textbook_id,
                piece.number,
                title,
                piece.text,
                piece.page_from,
                piece.page_to,
            ),
        ).lastrowid
        # Совпадающие и номером, и названием куски — это одна глава,
        # распознанная дважды: второй дополняет первую, а не плодит двойник.
        have[(piece.number, title)] = fresh


def continue_book(
    conn: sqlite3.Connection, textbook_id: int, subject_id: int
) -> int:
    """Продолжить эту книгу в другом предмете (следующий год). Возвращает новую.

    Исключение из общего правила «книги не копируются»: у изданий на два класса
    («География. 5—6 классы») та же книга нужна и в следующем году, а завести
    её заново значит ещё раз ждать распознавание всех страниц. Копируется
    только эта книга и по явной просьбе родителя — не весь список.

    Файл при этом ОДИН на две записи, физической копии на шаре не делается:
    двести мегабайт по CIFS в запросном пути — это не то, что делают ради
    записи в справочнике. Владение решается при удалении: файл стирается
    только тогда, когда на него не осталось других ссылок (см. `app/deletion.py`).
    """
    book = conn.execute(
        "SELECT b.*, s.child_id FROM textbook b JOIN subject s ON s.id = b.subject_id"
        " WHERE b.id = ?",
        (textbook_id,),
    ).fetchone()
    if book is None:
        raise NotFound("Такой книги нет.")
    target = conn.execute(
        "SELECT id, child_id, year FROM subject WHERE id = ?", (subject_id,)
    ).fetchone()
    if target is None:
        raise NotFound("Такого предмета нет.")
    if target["child_id"] != book["child_id"]:
        raise Invalid("Это предмет другого ученика.")
    if target["id"] == book["subject_id"]:
        raise Invalid("Эта книга уже относится к этому предмету.")

    with conn:
        fresh = conn.execute(
            # `page_offset_for` едет вместе со смещением: файл у двух записей
            # один и тот же, и заставлять родителя перепроверять то, что он уже
            # проверил, значит поднимать тревогу на пустом месте.
            "INSERT INTO textbook (subject_id, title, authors, edition, year, kind,"
            " isbn, file_path, parse_status, parse_error, page_count, pages_read,"
            " page_offset, page_offset_for)"
            " SELECT ?, title, authors, edition, year, kind, isbn, file_path,"
            " parse_status, parse_error, page_count, pages_read, page_offset,"
            " page_offset_for FROM textbook WHERE id = ?",
            (subject_id, textbook_id),
        ).lastrowid
        # Главы с текстом переезжают вместе с книгой — ради них всё и делается.
        # Отметка текущей главы не копируется: новый год начинается с другой.
        # `from_file` — копируется: без него все главы копии считались
        # набранными руками, и замена файла у неё оставляла оглавление прежнего
        # издания (см. `_forget_derived_text`).
        # `parent_id` — нет: вложенных глав не заводит ни один путь (форма даёт
        # название и номер, разбор PDF — плоский список). Появится вложенность —
        # копировать по одной главе, сверяя старые id с новыми.
        conn.execute(
            "INSERT INTO chapter (textbook_id, number, title, text, page_from, page_to,"
            " from_file)"
            " SELECT ?, number, title, text, page_from, page_to, from_file FROM chapter"
            " WHERE textbook_id = ? ORDER BY id",
            (fresh, textbook_id),
        )
        # Страницы — тоже. Без них у продолженной книги «с. 14» не находило
        # ничего: главы и счётчики копировались, а `book_page` оставалась у
        # исходной записи, и половина книги переезжала, а половина нет.
        conn.execute(
            "INSERT INTO book_page (textbook_id, number, text, read_at)"
            " SELECT ?, number, text, read_at FROM book_page WHERE textbook_id = ?",
            (fresh, textbook_id),
        )
    return int(fresh)


def search_chapters(
    conn: sqlite3.Connection, child_id: int, query: str, limit: int = 10
) -> list[sqlite3.Row]:
    """Поиск по учебникам этого ребёнка. Чужие книги не ищутся вовсе.

    Запрос очищается до слов: FTS5 понимает свой синтаксис, и `"` или `*` из
    детского ввода превращают поиск в синтаксическую ошибку. Слова
    склеиваются через OR — школьник ищет «периметр прямоугольника», а глава
    называется «Площадь прямоугольника».
    """
    words = [word for word in re.split(r"[^\w-]+", query, flags=re.UNICODE) if len(word) > 2]
    if not words:
        return []
    expression = " OR ".join(f'"{word}"' for word in words)

    return list(
        conn.execute(
            "SELECT ch.id, ch.title, ch.number, ch.textbook_id, b.title AS textbook_title,"
            " s.name AS subject_name,"
            " snippet(chapter_fts, 1, '[', ']', '…', 18) AS excerpt"
            " FROM chapter_fts"
            " JOIN chapter ch ON ch.id = chapter_fts.rowid"
            " JOIN textbook b ON b.id = ch.textbook_id"
            " JOIN subject s ON s.id = b.subject_id"
            " WHERE chapter_fts MATCH ? AND s.child_id = ?"
            " ORDER BY rank LIMIT ?",
            (expression, child_id, limit),
        )
    )
