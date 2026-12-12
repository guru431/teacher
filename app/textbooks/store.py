import hashlib
import json
import logging
import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from app.deletion import _remember_to_erase, erase_pending, record_identity
from app.errors import Conflict, Invalid, NotFound
from app.textbooks.pdf import Piece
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
    *,
    commit: bool = True,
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
    if commit:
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
            _remember_outline(conn, textbook_id)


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


def _remember_outline(conn: sqlite3.Connection, textbook_id: int) -> None:
    if conn.execute(
        "SELECT 1 FROM edition_chapter_snapshot WHERE textbook_id = ?", (textbook_id,)
    ).fetchone() is None:
        conn.execute(
            "INSERT INTO edition_chapter_snapshot"
            " (textbook_id, chapter_id, number, title, page_from, page_to, is_current)"
            " SELECT textbook_id, id, number, title, page_from, page_to, is_current"
            " FROM chapter WHERE textbook_id = ? AND outline_retired = 0 ORDER BY id",
            (textbook_id,),
        )
    conn.execute(
        "UPDATE textbook SET outline_needs_review = 1 WHERE id = ?"
        " AND EXISTS (SELECT 1 FROM edition_chapter_snapshot WHERE textbook_id = ?)",
        (textbook_id, textbook_id),
    )


def outline_identity_of(
    conn: sqlite3.Connection, book: sqlite3.Row, chapters: list[sqlite3.Row] | None = None,
) -> str:
    """Версия файла и именно того списка глав, который проверяет родитель."""
    if chapters is None:
        chapters = list_chapters(conn, book["id"])
    fields = ("title", "authors", "edition", "isbn", "file_path", "year",
              "outline_needs_review", "parse_status", "pages_read", "last_chapter_id")
    chapter_fields = ("id", "parent_id", "number", "title", "page_from", "page_to", "is_current")
    version = [
        record_identity(conn, "textbook", book["id"]),
        [book[field] for field in fields],
        [[record_identity(conn, "chapter", chapter["id"]),
          *(chapter[field] for field in chapter_fields)] for chapter in chapters],
        [list(row) for row in _outline_snapshot(conn, book["id"])],
    ]
    return hashlib.sha256(json.dumps(version, ensure_ascii=False).encode()).hexdigest()


def _outline_snapshot(conn: sqlite3.Connection, textbook_id: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM edition_chapter_snapshot WHERE textbook_id = ? ORDER BY id",
        (textbook_id,),
    ))


def compare_outlines(conn: sqlite3.Connection, book: sqlite3.Row) -> dict:
    chapters = list_chapters(conn, book["id"])
    snapshot = _outline_snapshot(conn, book["id"])
    # Уже начатые сверки, созданные старой версией приложения, не имеют снимка.
    # Текущий список всё равно показываем, чтобы его можно было проверить.
    loaded = book["parse_status"] in ("done", "partial")
    old_ids = {row["chapter_id"] for row in snapshot}
    candidates = [
        chapter for chapter in chapters
        if chapter["id"] not in old_ids or (loaded and chapter["page_from"] is not None)
    ]
    matched = set()
    comparisons = []
    for old in snapshot:
        same_id = next((chapter for chapter in candidates if chapter["id"] == old["chapter_id"]), None)
        same_title = [
            chapter for chapter in candidates if chapter["title"].casefold() == old["title"].casefold()
        ]
        exact = [chapter for chapter in same_title if chapter["number"] == old["number"]]
        best = exact or same_title
        match = same_id or (best[0] if len(best) == 1 else None)
        if match:
            matched.add(match["id"])
        plans = list(conn.execute(
            "SELECT lm.id, lm.date, lm.text, pc.reviewed_at FROM preparation_chapter pc"
            " JOIN preparation p ON p.id = pc.preparation_id"
            " JOIN lesson_mark lm ON lm.id = p.mark_id WHERE pc.chapter_id = ?"
            " ORDER BY lm.date, lm.id",
            (old["chapter_id"],),
        ))
        comparisons.append({"old": old, "match": match, "plans": plans})
    return {
        "stamp": outline_identity_of(conn, book, chapters),
        "comparisons": comparisons,
        "candidates": candidates,
        "added": [chapter for chapter in candidates if chapter["id"] not in matched],
        "chapters": chapters,
    }


def map_outline_chapter(
    conn: sqlite3.Connection, book: sqlite3.Row, snapshot_id: int, chapter_id: int, stamp: str,
) -> None:
    """Перенести текущую отметку, закладку и планы, сохранив главы истории."""
    review = compare_outlines(conn, book)
    if review["stamp"] != stamp or not book["outline_needs_review"]:
        raise Conflict("Оглавление изменилось. Откройте сверку снова.")
    if not any(chapter["id"] == chapter_id for chapter in review["candidates"]):
        raise NotFound("Такой главы в новом оглавлении нет.")
    old = next((row["old"] for row in review["comparisons"] if row["old"]["id"] == snapshot_id), None)
    if old is None:
        raise NotFound("Такой главы в прежнем оглавлении нет.")
    previous_id = old["chapter_id"]
    if previous_id == chapter_id:
        return
    if previous_id is not None:
        old_chapter = conn.execute(
            "SELECT is_current FROM chapter WHERE id = ? AND textbook_id = ?",
            (previous_id, book["id"]),
        ).fetchone()
        if old_chapter is None:
            raise NotFound("Такой главы в прежнем оглавлении нет.")
        conn.execute(
            "INSERT INTO preparation_chapter (preparation_id, chapter_id, reviewed_at)"
            " SELECT preparation_id, ?, reviewed_at FROM preparation_chapter WHERE chapter_id = ?"
            " ON CONFLICT (preparation_id, chapter_id) DO UPDATE"
            " SET reviewed_at = COALESCE(MAX(preparation_chapter.reviewed_at, excluded.reviewed_at),"
            " preparation_chapter.reviewed_at, excluded.reviewed_at)",
            (chapter_id, previous_id),
        )
        conn.execute("DELETE FROM preparation_chapter WHERE chapter_id = ?", (previous_id,))
        conn.execute(
            "UPDATE chapter SET outline_retired = 1, is_current = 0 WHERE id = ?", (previous_id,),
        )
        if old_chapter["is_current"]:
            conn.execute("UPDATE chapter SET is_current = 1 WHERE id = ?", (chapter_id,))
        conn.execute(
            "UPDATE textbook SET last_chapter_id = ? WHERE id = ? AND last_chapter_id = ?",
            (chapter_id, book["id"], previous_id),
        )
    conn.execute(
        "UPDATE edition_chapter_snapshot SET chapter_id = ?"
        " WHERE textbook_id = ? AND (id = ? OR chapter_id = ?)",
        (chapter_id, book["id"], snapshot_id, previous_id),
    )


def confirm_outline(conn: sqlite3.Connection, book: sqlite3.Row, stamp: str) -> None:
    if stamp != outline_identity_of(conn, book) or not book["outline_needs_review"]:
        raise Conflict("Книга изменилась после открытия страницы. Сверьте новое оглавление ещё раз.")
    if book["parse_status"] == "done":
        conn.execute(
            "UPDATE chapter SET outline_retired = 1, is_current = 0"
            " WHERE textbook_id = ? AND from_file = 1 AND page_from IS NULL",
            (book["id"],),
        )
        conn.execute(
            "UPDATE textbook SET last_chapter_id = NULL WHERE id = ?"
            " AND last_chapter_id IN (SELECT id FROM chapter WHERE outline_retired = 1)",
            (book["id"],),
        )
    conn.execute("DELETE FROM edition_chapter_snapshot WHERE textbook_id = ?", (book["id"],))
    conn.execute("UPDATE textbook SET outline_needs_review = 0 WHERE id = ?", (book["id"],))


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
            "SELECT * FROM chapter WHERE textbook_id = ? AND outline_retired = 0 ORDER BY id",
            (textbook_id,),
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
        "SELECT textbook_id FROM chapter WHERE id = ? AND outline_retired = 0", (chapter_id,)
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
    *,
    expected_identity: str | None = None,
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
    identity = expected_identity or record_identity(conn, "textbook", textbook_id)
    book = conn.execute(
        "SELECT file_path FROM textbook WHERE id = ?", (textbook_id,)
    ).fetchone()
    if book is None:
        raise NotFound("Такого учебника нет.")
    require_file_version(conn, textbook_id, book["file_path"], identity)

    target, pages = copy_pdf(conn, source, files_root, moment, prefix=str(textbook_id))
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            require_file_version(conn, textbook_id, book["file_path"], identity)
            if book["file_path"]:
                _remember_outline(conn, textbook_id)
            conn.execute(
                "UPDATE textbook SET file_path = ?, parse_status = 'pending',"
                " parse_error = NULL, page_count = ?, pages_read = 0 WHERE id = ?",
                (str(target), pages, textbook_id),
            )
            _forget_derived_text(conn, textbook_id)
            if book["file_path"] and conn.execute(
                "SELECT 1 FROM textbook WHERE file_path = ?", (book["file_path"],)
            ).fetchone() is None:
                _remember_to_erase(conn, [book["file_path"]], moment)
    except BaseException:
        discard_files(conn, [target], moment)
        raise
    if book["file_path"]:
        erase_pending(conn, moment)
    return target


def discard_files(conn: sqlite3.Connection, files: list[Path], moment: datetime) -> None:
    if files:
        with conn:
            _remember_to_erase(conn, [str(file) for file in files], moment)
        erase_pending(conn, moment)


def copy_pdf(
    conn: sqlite3.Connection, source: Path, files_root: Path, moment: datetime, *, prefix: str,
) -> tuple[Path, int]:
    """Проверить staging и подготовить уникальную копию до записи ссылки в БД."""
    from app.health import with_deadline
    from app.textbooks.pdf import NotAPdf, verify_pdf

    # Файл проверяется в staging, ДО того как он заменит прежний. Иначе
    # повреждённый PDF уносил с собой работающую книгу: путь менялся, старый
    # файл стирался, а разбор падал уже после этого.
    try:
        pages = verify_pdf(source)
    except NotAPdf as error:
        raise Invalid(f"Этот файл приложить нельзя: {error}.") from None

    target_dir = files_root / "textbooks"
    stamp = moment.strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"{prefix}-{stamp}-{uuid4().hex}.pdf"

    def copy() -> Path:
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return target

    deadline = COPY_DEADLINE_BASE + source.stat().st_size / COPY_BYTES_PER_SECOND
    if with_deadline(f"attach-{target.name}", copy, None, timeout=deadline) is None:
        discard_files(conn, [target], moment)
        raise Invalid(
            "Файл не удалось положить в хранилище: шара недоступна или не ответила"
            " вовремя. Прежний файл книги на месте — попробуйте позже."
        )

    return target, pages


def _forget_derived_text(conn: sqlite3.Connection, textbook_id: int) -> None:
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
        f"DELETE FROM chapter WHERE textbook_id = ? AND {_UNREFERENCED_AUTOMATIC}",
        (textbook_id,),
    )
    conn.execute(
        "UPDATE chapter SET text = NULL, page_from = NULL, page_to = NULL"
        " WHERE textbook_id = ?",
        (textbook_id,),
    )


_UNREFERENCED_AUTOMATIC = (
    "from_file = 1 AND outline_retired = 0 AND is_current = 0"
    " AND NOT EXISTS (SELECT 1 FROM task WHERE chapter_id = chapter.id)"
    " AND NOT EXISTS (SELECT 1 FROM topic WHERE chapter_id = chapter.id)"
    " AND NOT EXISTS (SELECT 1 FROM quiz WHERE chapter_id = chapter.id)"
    " AND NOT EXISTS (SELECT 1 FROM preparation_chapter WHERE chapter_id = chapter.id)"
    " AND NOT EXISTS (SELECT 1 FROM chapter sub WHERE sub.parent_id = chapter.id)"
    " AND NOT EXISTS (SELECT 1 FROM textbook b WHERE b.last_chapter_id = chapter.id)"
)


def require_file_version(
    conn: sqlite3.Connection, textbook_id: int, expected_path: str | None, identity: str,
) -> None:
    book = conn.execute("SELECT file_path FROM textbook WHERE id = ?", (textbook_id,)).fetchone()
    if book is None:
        raise NotFound("Такого учебника нет.")
    if book["file_path"] != expected_path or record_identity(conn, "textbook", textbook_id) != identity:
        raise Conflict("Файл книги уже заменили. Откройте новое издание.")


def parse_file(
    conn: sqlite3.Connection, textbook_id: int, moment: datetime, *,
    source: Path, expected_path: Path | None = None, expected_identity: str | None = None,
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
    if expected_path is None:
        # При запуске непосредственно по опубликованному файлу источник сам
        # задаёт версию. Локальный staging передаётся вместе с путём копии.
        expected_path = source
    version = str(expected_path)
    identity = expected_identity or record_identity(conn, "textbook", textbook_id)
    require_file_version(conn, textbook_id, version, identity)

    parsed = read_pdf(source)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        require_file_version(conn, textbook_id, version, identity)
        save_pdf_text(conn, textbook_id, parsed, moment)
    if parsed.error_message:
        raise Invalid(parsed.error_message)
    return len(parsed.pieces)


@dataclass(frozen=True)
class ParsedPdf:
    pages: list[str]
    pieces: list[Piece]
    error: str | None = None
    error_message: str | None = None


def read_pdf(source: Path) -> ParsedPdf:
    """Разобрать локальный файл до того, как вызывающий код откроет транзакцию."""
    from app.textbooks.pdf import NoTextLayer, read_pages, split_into_chapters

    try:
        pages = read_pages(source)
        return ParsedPdf(pages, split_into_chapters(pages))
    except NoTextLayer:
        return ParsedPdf(
            [], [], "scan",
            "В этом файле нет текстового слоя — это скан страниц. Разобрать его"
            " можно распознаванием: `python -m app.textbooks.ocr --textbook N`.",
        )
    except Exception as error:
        log.warning("разбор PDF учебника не удался", exc_info=True)
        return ParsedPdf(
            [], [], "broken",
            f"Файл не разбирается ({type(error).__name__}) — похоже, он повреждён.",
        )


def save_pdf_text(
    conn: sqlite3.Connection, textbook_id: int, parsed: ParsedPdf, moment: datetime,
) -> None:
    """Сохранить результат разбора в транзакции вызывающего кода."""
    if parsed.error:
        _mark_failed_in_transaction(conn, textbook_id, parsed.error)
        return
    _store_pieces(conn, textbook_id, parsed.pieces, complete=True)
    _store_pages(conn, textbook_id, parsed.pages, moment)
    conn.execute(
        "UPDATE textbook SET parse_status = 'done', parse_error = NULL,"
        " page_count = ?, pages_read = ? WHERE id = ?",
        (len(parsed.pages), len(parsed.pages), textbook_id),
    )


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


def _mark_failed(
    conn: sqlite3.Connection, textbook_id: int, expected_path: str, identity: str, reason: str,
) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        require_file_version(conn, textbook_id, expected_path, identity)
        _mark_failed_in_transaction(conn, textbook_id, reason)


def _mark_failed_in_transaction(conn: sqlite3.Connection, textbook_id: int, reason: str) -> None:
    conn.execute(
        "UPDATE textbook SET parse_status = 'failed', parse_error = ?,"
        " pages_read = (SELECT COUNT(*) FROM book_page WHERE textbook_id = ?)"
        " WHERE id = ?",
        (reason, textbook_id, textbook_id),
    )


def _store_pieces(
    conn: sqlite3.Connection, textbook_id: int, pieces: list, *, complete: bool = False,
) -> None:
    """Разложить разобранные куски по главам книги.

    Главы сверяются по паре «номер и название», как и ввоз оглавления. По
    одному названию «Повторение» после первой главы и после десятой считались
    одной главой: первая оставалась без текста, вторая получала оба фрагмента
    подряд и сохраняла только последний.

    Транзакцией владеет вызывающий код, который записывает и статус разбора.
    """
    chapters = list_chapters(conn, textbook_id)
    have = {
        (row["number"], row["title"]): row["id"]
        for row in chapters
    }
    used = set()
    for piece in pieces:
        title = piece.title[:TITLE_MAX]
        found = have.get((piece.number, title))
        if found is not None:
            used.add(found)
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
        used.add(fresh)
    if not complete:
        return
    stale = [(row["id"],) for row in chapters if row["from_file"] and row["id"] not in used]
    if stale:
        deleted = conn.executemany(
            f"DELETE FROM chapter WHERE id = ? AND {_UNREFERENCED_AUTOMATIC}", stale,
        ).rowcount
        # Главы со ссылками остаются для сверки. Текст и номера страниц уже
        # принадлежат новому полному разбору, поэтому прежние убираем из поиска.
        if deleted != len(stale):
            _remember_outline(conn, textbook_id)
            conn.executemany(
                "UPDATE chapter SET text = NULL, page_from = NULL, page_to = NULL WHERE id = ?",
                stale,
            )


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
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        book = conn.execute(
            "SELECT b.subject_id, s.child_id FROM textbook b JOIN subject s ON s.id = b.subject_id"
            " WHERE b.id = ?",
            (textbook_id,),
        ).fetchone()
        if book is None:
            raise NotFound("Такой книги нет.")
        target = conn.execute(
            "SELECT id, child_id FROM subject WHERE id = ?", (subject_id,)
        ).fetchone()
        if target is None:
            raise NotFound("Такого предмета нет.")
        if target["child_id"] != book["child_id"]:
            raise Invalid("Это предмет другого ученика.")
        if target["id"] == book["subject_id"]:
            raise Invalid("Эта книга уже относится к этому предмету.")
        fresh = conn.execute(
            # `page_offset_for` едет вместе со смещением: файл у двух записей
            # один и тот же, и заставлять родителя перепроверять то, что он уже
            # проверил, значит поднимать тревогу на пустом месте.
            "INSERT INTO textbook (subject_id, title, authors, edition, year, kind,"
            " isbn, file_path, parse_status, parse_error, page_count, pages_read,"
            " page_offset, page_offset_for, outline_needs_review)"
            " SELECT ?, title, authors, edition, year, kind, isbn, file_path,"
            " parse_status, parse_error, page_count, pages_read, page_offset,"
            " page_offset_for, outline_needs_review FROM textbook WHERE id = ?",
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
            " WHERE textbook_id = ? AND outline_retired = 0 ORDER BY id",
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
        snapshot = _outline_snapshot(conn, textbook_id)
        if snapshot:
            ids = {
                old["id"]: new["id"]
                for old, new in zip(list_chapters(conn, textbook_id), list_chapters(conn, fresh))
            }
            conn.executemany(
                "INSERT INTO edition_chapter_snapshot"
                " (textbook_id, chapter_id, number, title, page_from, page_to, is_current)"
                " VALUES (?, ?, ?, ?, ?, ?, 0)",
                [(fresh, ids.get(row["chapter_id"]), row["number"], row["title"],
                  row["page_from"], row["page_to"]) for row in snapshot],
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
            " WHERE chapter_fts MATCH ? AND s.child_id = ? AND ch.outline_retired = 0"
            " ORDER BY rank LIMIT ?",
            (expression, child_id, limit),
        )
    )
