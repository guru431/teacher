import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.db import connect, migrate
from app.errors import Invalid
from app.profile.store import add_child, add_subject
from tests.conftest import PDF_BYTES
from app.textbooks.store import (
    add_chapter,
    add_textbook,
    get_current_chapter,
    list_chapters,
    list_textbooks,
    set_current_chapter,
)

# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


@pytest.fixture
def conn(tmp_path, migrated_template):
    """Своя база на тест, но схема разворачивается один раз за прогон.

    Здесь стоял `migrate()` на каждый тест — 0,4 секунды, и на трёх десятках
    тестов это заметная доля шестидесятисекундного бюджета. Общий шаблон уже
    есть в `conftest`, и `migrate()` на копии просто не находит неприменённого.
    """
    target = tmp_path / "t.db"
    shutil.copyfile(migrated_template, target)
    connection = connect(target)
    migrate(connection, MIGRATIONS)
    return connection


@pytest.fixture
def subject_id(conn):
    child_id = add_child(conn, "Старший", grade=5, login="uch86", password="пароль-ученика", now=NOW)
    return add_subject(conn, child_id, "Математика", year=2026)


def test_current_chapter_is_unique_per_textbook(conn, subject_id):
    book = add_textbook(conn, subject_id, "Математика 5 класс", authors="Виленкин")
    first = add_chapter(conn, book, "Натуральные числа", number="1")
    second = add_chapter(conn, book, "Дроби", number="2")

    set_current_chapter(conn, book, first)
    set_current_chapter(conn, book, second)

    current = get_current_chapter(conn, book)
    assert current["id"] == second
    marked = conn.execute(
        "SELECT COUNT(*) AS n FROM chapter WHERE textbook_id = ? AND is_current = 1",
        (book,),
    ).fetchone()
    assert marked["n"] == 1


def test_numbered_paragraph_reuses_manual_chapter_and_keeps_repeated_pages(conn, subject_id):
    from app.textbooks.pdf import Piece
    from app.textbooks.store import _store_pieces, import_outline

    book = add_textbook(conn, subject_id, "Математика")
    chapter = add_chapter(conn, book, "Дроби", "12")
    assert import_outline(conn, book, [("§ 12", "Дроби")]) == 0
    pieces = [
        Piece("§ 12", "Дроби", "Первая страница", 2, 2),
        Piece("§ 12", "Дроби", "Вторая страница", 3, 3),
    ]
    for _ in range(2):
        with conn:
            _store_pieces(conn, book, pieces, complete=True)
    [stored] = list_chapters(conn, book)
    assert stored["id"] == chapter
    assert (stored["page_from"], stored["page_to"]) == (2, 3)
    assert stored["text"] == "Первая страница\nВторая страница"


def test_merge_keeps_references_and_refreshes_chapter_search(conn, subject_id):
    from app.schedule.store import add_mark
    from app.textbooks.pdf import Piece
    from app.textbooks.store import _store_pieces, merge_chapter
    from app.tutor.preparation import preparation, save_preparation
    from app.tutor.store import add_task, ensure_topic, update_mastery

    book = add_textbook(conn, subject_id, "Математика")
    with conn:
        _store_pieces(conn, book, [
            Piece("1", "Дроби", "Правило", 2, 3),
            Piece("2", "Лишняя граница", "Текст упражнения", 4, 5),
        ])
    first, fragment = [row["id"] for row in list_chapters(conn, book)]
    subchapter = add_chapter(conn, book, "Пример", parent_id=fragment)
    set_current_chapter(conn, book, fragment)
    child_id = conn.execute("SELECT child_id FROM subject WHERE id = ?", (subject_id,)).fetchone()[0]
    with conn:
        conn.execute("UPDATE textbook SET last_chapter_id = ? WHERE id = ?", (fragment, book))
    mark = add_mark(conn, child_id, NOW.date().isoformat(), "test", text="Контрольная", moment=NOW)
    save_preparation(conn, child_id, mark, subject_id, [first, fragment], NOW)
    task = add_task(conn, child_id, "Дроби", NOW, subject_id=subject_id, chapter_id=fragment)
    topic = ensure_topic(conn, subject_id, fragment)
    update_mastery(conn, child_id, topic, correct=True, today=NOW.date())

    merge_chapter(conn, book, fragment, first)

    result, child_chapter = list_chapters(conn, book)
    assert (result["id"], result["text"], result["page_from"], result["page_to"]) == (
        first, "Правило\n\nТекст упражнения", 2, 5,
    )
    assert result["is_current"] == 1
    assert (child_chapter["id"], child_chapter["parent_id"]) == (subchapter, first)
    assert conn.execute("SELECT chapter_id FROM topic WHERE id = ?", (topic,)).fetchone()[0] == first
    assert conn.execute("SELECT chapter_id FROM task WHERE id = ?", (task,)).fetchone()[0] == first
    assert conn.execute("SELECT last_chapter_id FROM textbook WHERE id = ?", (book,)).fetchone()[0] == first
    _, [planned] = preparation(conn, child_id, mark)
    assert planned["id"] == first and planned["level"] == "shaky"
    assert [row[0] for row in conn.execute(
        "SELECT rowid FROM chapter_fts WHERE chapter_fts MATCH 'упражнения'",
    )] == [first]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_pdf_with_empty_aes_open_password_is_readable(tmp_path):
    from pypdf import PdfWriter

    from app.textbooks.pdf import NotAPdf, read_pages, verify_pdf

    for password in ("", "required-password"):
        path = tmp_path / "edition.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt(password, owner_password="publisher", algorithm="AES-256")
        writer.write(path)
        if password:
            with pytest.raises(NotAPdf, match="файл защищён паролем"):
                verify_pdf(path)
        else:
            assert verify_pdf(path) == 1
            assert read_pages(path) == [""]


def test_marking_the_current_chapter_leaves_the_search_index_alone(conn, subject_id):
    """Триггер индекса срабатывал на правку любой колонки главы.

    Отметка текущей главы снимается со всего учебника, и каждое открытие главы
    удаляло и заново вставляло в FTS текст всех глав книги.
    """
    book = add_textbook(conn, subject_id, "Математика 5 класс")
    chapters = [add_chapter(conn, book, f"Глава {n}", number=str(n)) for n in range(1, 4)]

    before = conn.total_changes
    set_current_chapter(conn, book, chapters[0])

    # Три снятые отметки и одна поставленная — и ни одной строки индекса.
    assert conn.total_changes - before == 4


def test_new_textbook_has_no_current_chapter(conn, subject_id):
    book = add_textbook(conn, subject_id, "Русский язык 5 класс")

    assert get_current_chapter(conn, book) is None
    assert list_textbooks(conn, subject_id)[0]["parse_status"] == "none"


def test_headings_are_found_even_without_a_paragraph_number():
    """В живом учебнике номер параграфа нарисован графикой, а не текстом.

    У Мединского (2026) со страницы вычитывается «§ Древнейшие люди» — шаблон
    с обязательной цифрой после § не находил там ни одного параграфа, и
    трёхсотстраничная книга легла бы одним куском «Весь учебник».
    """
    from app.textbooks.pdf import split_into_chapters

    pages = [
        "10 ГЛАВА I\n§ Древнейшие люди\nВ чём отличие древнейшего человека?\n" + "текст " * 30,
        "§ 2. Первобытные охотники\nОхота была коллективной.\n" + "текст " * 30,
        "14. Деление с остатком\nЧисло делится с остатком.\n" + "текст " * 30,
    ]

    pieces = split_into_chapters(pages)

    assert [piece.title for piece in pieces] == [
        "Древнейшие люди",
        "Первобытные охотники",
        "Деление с остатком",
    ]
    assert pieces[1].number == "§ 2"


def test_scanned_textbook_is_recognised_page_by_page(
    client, conn_factory, accounts, monkeypatch, tmp_path
):
    """Скан читается моделью постранично и раскладывается по главам.

    Большинство школьных учебников в сети — сканы без текстового слоя:
    обычный разбор про них честно говорит «это скан», и без распознавания
    полка остаётся пустой.
    """
    from app.llm import Reply
    from app.profile.store import add_subject
    from app.textbooks import ocr
    from app.textbooks.store import add_textbook, import_outline

    seen = []

    def fake_render(pdf, number, workdir):
        page = workdir / f"p{number}.jpg"
        page.write_bytes(b"\xff\xd8jpeg")
        return page

    def fake_ask(conn, role, messages, **kwargs):
        seen.append(role)
        number = len(seen)
        text = (
            "27. Сравнение дробей\nРавные дроби на прямой — одна точка. " + "текст " * 40
            if number == 1
            else "28. Правильные и неправильные дроби\nЧислитель меньше знаменателя. "
            + "текст " * 40
        )
        return Reply(text, "gemma4:12b", 5, 5, 0.0)

    monkeypatch.setattr(ocr, "render_page", fake_render)
    monkeypatch.setattr(ocr, "ask", fake_ask)
    monkeypatch.setattr(
        "pypdf.PdfReader", lambda path: type("R", (), {"pages": [None, None]})()
    )

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        book = add_textbook(conn, subject, "Математика 5")
        import_outline(conn, book, [("27", "Сравнение дробей")])
        scan = tmp_path / "scan.pdf"
        scan.write_bytes(PDF_BYTES)
        conn.execute("UPDATE textbook SET file_path = ? WHERE id = ?", (str(scan), book))
        conn.commit()

        ocr.recognise(conn, book)

        chapters = list(
            conn.execute(
                "SELECT title, text FROM chapter WHERE textbook_id = ? ORDER BY id", (book,)
            )
        )
        status = conn.execute(
            "SELECT parse_status FROM textbook WHERE id = ?", (book,)
        ).fetchone()[0]

    assert status == "done"
    titles = [row["title"] for row in chapters]
    assert "Сравнение дробей" in titles
    # Глава из оглавления дополнена текстом, а не продублирована.
    assert titles.count("Сравнение дробей") == 1
    assert "Равные дроби" in dict((r["title"], r["text"]) for r in chapters)["Сравнение дробей"]


def test_book_is_a_textbook_until_said_otherwise(conn, subject_id):
    """Все книги, заведённые до появления тетрадей, — учебники."""
    book = add_textbook(conn, subject_id, "Математика 5 класс")

    row = conn.execute("SELECT kind FROM textbook WHERE id = ?", (book,)).fetchone()
    assert row["kind"] == "textbook"


def test_workbook_and_textbook_are_listed_apart(conn, subject_id):
    add_textbook(conn, subject_id, "Математика 5 класс")
    add_textbook(conn, subject_id, "Математика 5 класс. Рабочая тетрадь", kind="workbook")

    books = list_textbooks(conn, subject_id, kind="textbook")
    workbooks = list_textbooks(conn, subject_id, kind="workbook")

    assert [row["title"] for row in books] == ["Математика 5 класс"]
    assert [row["title"] for row in workbooks] == ["Математика 5 класс. Рабочая тетрадь"]
    # Без фильтра — по-прежнему обе: поиску и удалению вид безразличен.
    assert len(list_textbooks(conn, subject_id)) == 2


def test_unknown_book_kind_is_an_input_error(conn, subject_id):
    """400, а не IntegrityError из глубины: это ожидаемая ошибка ввода."""
    from app.errors import Invalid

    with pytest.raises(Invalid):
        add_textbook(conn, subject_id, "Задачник", kind="problem-book")


def test_outline_reads_the_number_with_or_without_a_space(conn, subject_id):
    """«§ 12. Название» и «§12. Название» — одна и та же глава на бумаге.

    Разбор по первому пробелу уводил первую форму в главу без номера.
    """
    from app.textbooks.store import import_outline, list_chapters
    from app.web.routes_parent import parse_outline

    book = add_textbook(conn, subject_id, "История 5 класс")
    import_outline(conn, book, parse_outline("§ 12. Древний Египет\n§13. Древняя Греция\nВведение"))

    chapters = {row["title"]: row["number"] for row in list_chapters(conn, book)}

    assert chapters == {"Древний Египет": "12", "Древняя Греция": "13", "Введение": None}


def test_outline_accepts_a_title_right_after_the_number_separator():
    from app.web.routes_parent import parse_outline

    assert parse_outline(
        "12.Название\n§13)Другая глава\n14—Ещё глава\n15 34 задачи\n2026 год\n1234.Название\nВведение"
    ) == [
        ("12", "Название"), ("13", "Другая глава"), ("14", "Ещё глава"),
        ("15", "34 задачи"), (None, "2026 год"), (None, "1234.Название"), (None, "Введение"),
    ]


def test_two_chapters_with_the_same_title_both_survive(conn, subject_id):
    """«Повторение» стоит и после первой главы, и после десятой."""
    from app.textbooks.store import import_outline, list_chapters
    from app.web.routes_parent import parse_outline

    book = add_textbook(conn, subject_id, "Математика 5 класс")
    added = import_outline(conn, book, parse_outline("5. Повторение\n12. Повторение"))

    assert added == 2
    assert [row["number"] for row in list_chapters(conn, book)] == ["5", "12"]
    # Повторный ввоз того же оглавления по-прежнему ничего не дублирует.
    assert import_outline(conn, book, parse_outline("5. Повторение\n12. Повторение")) == 0


def test_a_task_number_is_not_a_chapter_heading():
    """`re.IGNORECASE` делал «14. реши задачу» заголовком главы.

    Со страницы берётся один заголовок — первый, — и такое совпадение съедало
    настоящий.
    """
    from app.textbooks.pdf import split_into_chapters

    page = "14. реши задачу про яблоки\n" + "текст страницы " * 10
    real = "24. Объёмы\n" + "текст главы " * 10

    pieces = split_into_chapters([page, real] * 3, require_text_layer=False)

    assert [piece.number for piece in pieces] == ["24"] * 3


def test_reattaching_a_file_does_not_leave_the_old_one_on_the_share(conn, subject_id, tmp_path):
    """Имя нового файла собирается из времени — старый оставался навсегда."""
    from app.textbooks.store import attach_file

    book = add_textbook(conn, subject_id, "Математика 5 класс")
    source = tmp_path / "book.pdf"
    source.write_bytes(PDF_BYTES)
    root = tmp_path / "files"

    first = attach_file(conn, book, source, root, datetime(2026, 9, 1, 10, 0, tzinfo=UTC))
    second = attach_file(conn, book, source, root, datetime(2026, 9, 1, 11, 0, tzinfo=UTC))

    assert not first.exists(), "прежний файл книги остался на шаре"
    assert second.exists()


def test_page_count_is_known_from_the_moment_the_file_is_attached(conn, subject_id, tmp_path):
    """У скана число страниц оставалось неизвестным, хотя его уже посчитали.

    `verify_pdf` считает страницы ещё в staging, а записывались они только в
    успешной ветке разбора. Скан текстового слоя не имеет, разбор отвечает
    «это скан» — и родитель видел «скан без текста» без единой цифры, по
    которой можно прикинуть, сколько займёт распознавание.
    """
    from app.errors import Invalid
    from app.textbooks.store import attach_file, parse_file

    book = add_textbook(conn, subject_id, "Математика 5")
    source = tmp_path / "book.pdf"
    source.write_bytes(PDF_BYTES)

    attached = attach_file(conn, book, source, tmp_path / "files", NOW)

    assert conn.execute(
        "SELECT page_count FROM textbook WHERE id = ?", (book,)
    ).fetchone()["page_count"] == 1

    # Неудачный разбор число страниц не отменяет: файл-то на месте.
    with pytest.raises(Invalid):
        parse_file(conn, book, NOW, source=source, expected_path=attached)

    assert conn.execute(
        "SELECT page_count FROM textbook WHERE id = ?", (book,)
    ).fetchone()["page_count"] == 1


def test_isbn_is_stored_normalised_and_checked(conn, subject_id):
    """Опечатка в одном знаке даёт формально верный номер чужой книги."""
    from app.errors import Invalid
    from app.textbooks.store import update_textbook

    book = add_textbook(conn, subject_id, "Математика 5", isbn="978-5-09-102538-5")

    assert conn.execute(
        "SELECT isbn FROM textbook WHERE id = ?", (book,)
    ).fetchone()[0] == "9785091025385"

    with pytest.raises(Invalid):
        update_textbook(conn, book, "Математика 5", None, None, None, "978-5-09-102538-9")


def test_isbn_is_the_first_rung_of_the_search_ladder():
    """Он единственный различает вёрстки с разной нумерацией задач."""
    from app.books.search import build_queries

    ladder = build_queries("Математика 5 класс", "Виленкин", 5, "textbook", "9785091025385")

    assert ladder[0] == "9785091025385"
    # Вторая ступень — название без фамилии: в каталоге она склоняется, и
    # запрос с ней даёт ноль. Автор поднимает кандидата в `rank_by_author`.
    assert ladder[1] == "Математика 5 класс"


def test_a_broken_pdf_does_not_destroy_the_working_one(conn, subject_id, tmp_path):
    """Ручная загрузка проверяла только расширение.

    Воспроизведено: `bad.pdf` с непохожим на PDF содержимым менял путь книги,
    стирал прежний файл и падал внутри разборщика — книга оставалась и без
    старого файла, и с мусором вместо нового.
    """
    from app.errors import Invalid
    from app.textbooks.store import attach_file

    book = add_textbook(conn, subject_id, "Математика 5")
    good = tmp_path / "good.pdf"
    good.write_bytes(PDF_BYTES)
    root = tmp_path / "files"
    kept = attach_file(conn, book, good, root, NOW)

    bad = tmp_path / "bad.pdf"
    bad.write_bytes("%PDF-1.4 но дальше мусор".encode() + b"\x00" * 4096)
    with pytest.raises(Invalid, match="приложить нельзя"):
        attach_file(conn, book, bad, root, datetime(2026, 9, 1, 12, 0, tzinfo=UTC))

    assert kept.exists(), "прежний файл остался на месте"
    assert conn.execute(
        "SELECT file_path FROM textbook WHERE id = ?", (book,)
    ).fetchone()["file_path"] == str(kept)


def test_chapters_with_the_same_title_stay_apart(conn, subject_id):
    """«Повторение» стоит и после первой главы, и после десятой.

    Оба парсера строили сверку только по названию: первая глава оставалась без
    текста, вторая последовательно получала оба фрагмента и хранила последний.
    """
    from app.textbooks.pdf import Piece
    from app.textbooks.store import _store_pieces, list_chapters

    book = add_textbook(conn, subject_id, "Математика 5")
    _store_pieces(
        conn,
        book,
        [
            Piece(number="1", title="Повторение", text="первое", page_from=1, page_to=2),
            Piece(number="10", title="Повторение", text="второе", page_from=20, page_to=21),
        ],
    )

    assert [(row["number"], row["text"]) for row in list_chapters(conn, book)] == [
        ("1", "первое"),
        ("10", "второе"),
    ]


def test_ocr_that_read_nothing_is_a_failure_not_a_done_book(conn, subject_id, tmp_path, monkeypatch):
    """`read_page` превращал недоступную модель в пустую строку.

    Успешные страницы не считались, статус ставился `done` безусловно: пустая
    глава «Весь учебник» объявлялась готовым учебником.
    """
    from app.errors import Invalid
    from app.llm import LLMUnavailable
    from app.textbooks import ocr

    book = add_textbook(conn, subject_id, "География 5-6")
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(PDF_BYTES)
    conn.execute("UPDATE textbook SET file_path = ? WHERE id = ?", (str(scan), book))
    conn.commit()

    monkeypatch.setattr(ocr, "render_page", lambda pdf, number, workdir: scan)

    def silent(*args, **kwargs):
        raise LLMUnavailable("Ollama лежит")

    monkeypatch.setattr(ocr, "ask", silent)

    with pytest.raises(Invalid, match="Ни одной страницы"):
        ocr.recognise(conn, book)

    row = conn.execute(
        "SELECT parse_status, pages_read FROM textbook WHERE id = ?", (book,)
    ).fetchone()
    assert (row["parse_status"], row["pages_read"]) == ("failed", 0)
    assert conn.execute("SELECT COUNT(*) FROM chapter").fetchone()[0] == 0


def test_ocr_of_a_missing_file_names_the_reason(conn, subject_id, tmp_path):
    """Файл пропал с шары — команда называет причину, а не роняет трассировку.

    `_main` переводит в сообщение только `Invalid` и `NotFound`, а разборщик
    ронял своё исключение ещё до первой страницы.
    """
    from app.textbooks import ocr

    book = add_textbook(conn, subject_id, "География 5-6")
    conn.execute(
        "UPDATE textbook SET file_path = ? WHERE id = ?", (str(tmp_path / "нет.pdf"), book)
    )
    conn.commit()

    with pytest.raises(Invalid, match="не читается"):
        ocr.recognise(conn, book)


@pytest.mark.parametrize(("stop", "expected_code", "renders"), [
    ("daily", "budget", 0), ("run", "budget", 0), ("outage", "model", 5),
])
def test_ocr_preserves_previous_pages_when_no_new_page_is_read(
    conn, subject_id, tmp_path, monkeypatch, stop, expected_code, renders,
):
    from app.errors import Invalid
    from app.textbooks import ocr

    book = add_textbook(conn, subject_id, "Математика")
    file = tmp_path / "scan.pdf"
    conn.execute("UPDATE textbook SET file_path = ? WHERE id = ?", (str(file), book))
    conn.execute(
        "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, 1, 'Глава', ?)",
        (book, NOW.isoformat()),
    )
    conn.commit()
    rendered = []
    monkeypatch.setattr(ocr, "total_pages", lambda path: 30)
    monkeypatch.setattr(ocr, "render_page", lambda pdf, number, workdir: (
        rendered.append(number) or workdir / f"p{number}.jpg"
    ))
    monkeypatch.setattr(ocr, "read_page", lambda *args: None)
    if stop == "daily":
        monkeypatch.setattr(ocr, "spent_today", lambda *args: 0.7)
    with pytest.raises(Invalid, match="Ни одной страницы"):
        ocr.recognise(conn, book, max_usd=0 if stop == "run" else None)
    result = conn.execute(
        "SELECT parse_status, parse_error, pages_read FROM textbook WHERE id = ?", (book,),
    ).fetchone()
    assert tuple(result) == ("partial", expected_code, 1)
    assert len(rendered) == renders


@pytest.mark.parametrize("first, last", [(None, 0), (0, None), (-1, None), (3, 2)])
def test_ocr_refuses_a_page_range_outside_the_book(
    conn, subject_id, monkeypatch, tmp_path, first, last
):
    """`--to-page 0` значил «до конца книги»: граница разбиралась через `or`."""
    from app.errors import Invalid
    from app.textbooks import ocr

    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(PDF_BYTES)
    book = add_textbook(conn, subject_id, "Тетрадь")
    conn.execute("UPDATE textbook SET file_path = ? WHERE id = ?", (str(pdf), book))
    conn.commit()
    monkeypatch.setattr(ocr, "total_pages", lambda path: 4)
    monkeypatch.setattr(ocr, "render_page", lambda *args: pytest.fail("рендер начался"))

    with pytest.raises(Invalid, match="от 1 до 4"):
        ocr.recognise(conn, book, first=first, last=last)


def test_a_multi_year_book_can_be_continued_without_ocr_again(conn, subject_id):
    """Исключение из «книги не копируются»: издание на два класса.

    Заводить его заново значит ещё раз ждать распознавание всех страниц.
    """
    from app.textbooks.store import continue_book, list_chapters

    child_id = conn.execute("SELECT child_id FROM subject WHERE id = ?", (subject_id,)).fetchone()[0]
    next_year = add_subject(conn, child_id, "География", year=2027)
    book = add_textbook(conn, subject_id, "География 5—6 классы")
    conn.execute("UPDATE textbook SET file_path = '/шара/geo.pdf' WHERE id = ?", (book,))
    conn.execute(
        "INSERT INTO chapter (textbook_id, number, title, text, is_current)"
        " VALUES (?, '1', 'Земля', 'Текст про Землю', 1)",
        (book,),
    )
    conn.commit()

    fresh = continue_book(conn, book, next_year)

    kept = conn.execute("SELECT file_path, subject_id FROM textbook WHERE id = ?", (fresh,)).fetchone()
    assert kept["file_path"] == "/шара/geo.pdf", "файл один на две записи"
    assert kept["subject_id"] == next_year
    [chapter] = list_chapters(conn, fresh)
    assert chapter["text"] == "Текст про Землю"
    assert chapter["is_current"] == 0, "новый год начинается с другой главы"


@pytest.mark.parametrize("needs_review", [False, True])
def test_continued_book_keeps_edition_review_state(conn, subject_id, needs_review):
    from app.textbooks.store import compare_outlines, continue_book, update_textbook

    child_id = conn.execute("SELECT child_id FROM subject WHERE id = ?", (subject_id,)).fetchone()[0]
    next_year = add_subject(conn, child_id, "Математика", year=2027)
    book = add_textbook(conn, subject_id, "Учебник", edition="Первое")
    add_chapter(conn, book, "Тема", "1")
    if needs_review:
        update_textbook(conn, book, "Учебник", None, "Второе", None)
    fresh = continue_book(conn, book, next_year)
    continued = conn.execute("SELECT * FROM textbook WHERE id = ?", (fresh,)).fetchone()
    assert continued["outline_needs_review"] == int(needs_review)
    if needs_review:
        [old] = compare_outlines(conn, continued)["comparisons"]
        [chapter] = list_chapters(conn, fresh)
        assert old["old"]["chapter_id"] == chapter["id"]


def test_an_interrupted_recognition_keeps_what_it_read(conn, subject_id, monkeypatch, tmp_path):
    """Прежде остановка теряла сорок минут работы: страницы копились в памяти."""
    from app.textbooks import ocr

    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(PDF_BYTES)

    book = add_textbook(conn, subject_id, "Тетрадь")
    conn.execute("UPDATE textbook SET file_path = ? WHERE id = ?", (str(pdf), book))
    conn.commit()

    monkeypatch.setattr(ocr, "render_page", lambda pdf, number, workdir: tmp_path / "p.jpg")
    (tmp_path / "p.jpg").write_bytes(b"jpeg")

    def read_then_die(conn, image):
        if read_then_die.seen:
            raise KeyboardInterrupt
        read_then_die.seen = True
        return "Упражнение 1."

    read_then_die.seen = False
    monkeypatch.setattr(ocr, "read_page", read_then_die)
    monkeypatch.setattr(ocr, "total_pages", lambda path: 5)

    with pytest.raises(KeyboardInterrupt):
        ocr.recognise(conn, book, first=1)

    kept = list(conn.execute("SELECT number FROM book_page WHERE textbook_id = ?", (book,)))

    assert [row["number"] for row in kept] == [1]


def test_recognition_continues_from_the_first_unread_page(
    conn, subject_id, monkeypatch, tmp_path
):
    from app.textbooks import ocr

    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(PDF_BYTES)
    asked = []

    book = add_textbook(conn, subject_id, "Тетрадь")
    conn.execute("UPDATE textbook SET file_path = ? WHERE id = ?", (str(pdf), book))
    for number, text in ((1, ""), (3, "прочитанная страница 3")):
        conn.execute(
            "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, ?, ?, ?)",
            (book, number, text, "2026-09-15T08:00:00+00:00"),
        )
    conn.commit()

    monkeypatch.setattr(ocr, "total_pages", lambda path: 4)
    monkeypatch.setattr(ocr, "render_page", lambda pdf, number, workdir: workdir / f"p{number}.jpg")
    monkeypatch.setattr(ocr, "read_page", lambda conn, image: asked.append(image.stem) or "текст")

    ocr.recognise(conn, book)

    pages = [
        row["number"]
        for row in conn.execute(
            "SELECT number FROM book_page WHERE textbook_id = ? ORDER BY number", (book,)
        )
    ]
    state = conn.execute(
        "SELECT pages_read, parse_status FROM textbook WHERE id = ?", (book,)
    ).fetchone()

    assert asked == ["p2", "p4"]
    assert conn.execute(
        "SELECT text FROM book_page WHERE textbook_id = ? AND number = 3", (book,),
    ).fetchone()[0] == "прочитанная страница 3"
    assert pages == [1, 2, 3, 4]
    assert state["pages_read"] == 4
    assert state["parse_status"] == "done"


def test_recognition_removes_a_generated_fallback_after_reading_the_complete_scan(
    conn, subject_id, tmp_path, monkeypatch,
):
    from app.textbooks import ocr

    book, _ = _attached(conn, subject_id, tmp_path)
    add_chapter(conn, book, "Глава из ручного оглавления")
    monkeypatch.setattr(ocr, "total_pages", lambda path: 2)
    monkeypatch.setattr(ocr, "render_page", lambda pdf, number, workdir: workdir / f"p{number}.jpg")
    monkeypatch.setattr(ocr, "read_page", lambda conn, image: "Первый лист" if image.stem == "p1" else None)
    ocr.recognise(conn, book)
    assert "Весь учебник" in [chapter["title"] for chapter in list_chapters(conn, book)]

    monkeypatch.setattr(ocr, "read_page", lambda conn, image: "§ 2. Новая тема\nТекст темы")
    ocr.recognise(conn, book)
    assert [chapter["title"] for chapter in list_chapters(conn, book)] == [
        "Глава из ручного оглавления", "Новая тема",
    ]


def test_blank_page_requires_the_explicit_ocr_marker(conn, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.textbooks import ocr

    image = tmp_path / "page.jpg"
    image.write_bytes(b"synthetic-image")
    monkeypatch.setattr(ocr, "ask", lambda *args, **kwargs: SimpleNamespace(text=" \n"))
    assert ocr.read_page(conn, image) is None
    monkeypatch.setattr(ocr, "ask", lambda *args, **kwargs: SimpleNamespace(text=f" {ocr.BLANK_PAGE}\n"))
    assert ocr.read_page(conn, image) == ""


@pytest.mark.parametrize("old_result", ["parsed", "broken", "ocr"])
def test_processing_the_previous_pdf_cannot_change_the_new_edition(
    conn, subject_id, monkeypatch, tmp_path, old_result,
):
    from contextlib import closing

    from app.db import connect
    from app.errors import Conflict
    from app.textbooks import ocr, pdf, store

    book, attached = _attached(conn, subject_id, tmp_path)
    replacement = tmp_path / "replacement.pdf"
    replacement.write_bytes(PDF_BYTES)
    database = conn.execute("PRAGMA database_list").fetchone()["file"]

    def replace_then_read(*args):
        with closing(connect(Path(database))) as other:
            store.attach_file(other, book, replacement, tmp_path / "files", NOW)
        if old_result == "broken":
            raise IndexError("Прежний PDF не разбирается")
        return "старый текст" * 50 if old_result == "ocr" else ["старый текст" * 50] * 2

    with pytest.raises(Conflict, match="Файл книги уже заменили"):
        if old_result == "ocr":
            monkeypatch.setattr(ocr, "total_pages", lambda path: 2)
            monkeypatch.setattr(ocr, "render_page", lambda pdf, number, workdir: workdir / "p.jpg")
            monkeypatch.setattr(ocr, "read_page", replace_then_read)
            ocr.recognise(conn, book)
        else:
            monkeypatch.setattr(pdf, "read_pages", replace_then_read)
            store.parse_file(conn, book, NOW, source=attached)

    current = conn.execute("SELECT * FROM textbook WHERE id = ?", (book,)).fetchone()
    assert current["file_path"] != str(attached)
    assert (current["parse_status"], current["parse_error"], current["page_count"], current["pages_read"]) == (
        "pending", None, 1, 0,
    )
    assert conn.execute("SELECT COUNT(*) FROM book_page").fetchone()[0] == 0
    assert list_chapters(conn, book) == []


# --- жизненный цикл файла книги (аудит 2026-09-16) --------------------------


def _attached(conn, subject_id, tmp_path, title="Математика 5 класс"):
    """Книга с приложенным настоящим PDF."""
    from app.textbooks.store import attach_file

    book = add_textbook(conn, subject_id, title)
    source = tmp_path / f"{title}.pdf"
    source.write_bytes(PDF_BYTES)
    return book, attach_file(conn, book, source, tmp_path / "files", NOW)


def test_replacing_a_file_keeps_the_book_continued_into_the_next_year(
    conn, subject_id, tmp_path
):
    """Две записи делят один файл — замена у одной не должна стирать его у другой.

    Проверка оставшихся ссылок стояла при удалении записей и отсутствовала при
    замене файла: продолженная книга оставалась со ссылкой на стёртый PDF, а
    резервная копия базы содержимое файла не возвращает.
    """
    from app.textbooks.store import attach_file, continue_book

    child = conn.execute("SELECT child_id FROM subject WHERE id = ?", (subject_id,)).fetchone()
    next_year = add_subject(conn, child["child_id"], "География", year=2027)

    book, first_file = _attached(conn, subject_id, tmp_path, title="География 5—6")
    twin = continue_book(conn, book, next_year)
    assert conn.execute(
        "SELECT file_path FROM textbook WHERE id = ?", (twin,)
    ).fetchone()["file_path"] == str(first_file)

    replacement = tmp_path / "новое издание.pdf"
    replacement.write_bytes(PDF_BYTES)
    attach_file(conn, book, replacement, tmp_path / "files", NOW)

    assert first_file.exists(), "файл держит вторая запись — стирать его нельзя"
    assert conn.execute(
        "SELECT file_path FROM textbook WHERE id = ?", (twin,)
    ).fetchone()["file_path"] == str(first_file)


def test_replacing_a_file_forgets_the_text_of_the_previous_one(
    conn, subject_id, tmp_path
):
    """Новый файл — другая книга под той же записью, и старый текст не её.

    Прежде замена сохраняла страницы, тексты глав и `pages_read`: новый PDF
    объявлялся разобранным, не прочитав ни страницы, и помощник работал по
    чужому изданию при внешне исправной книге.
    """
    from app.textbooks.store import attach_file

    book, _ = _attached(conn, subject_id, tmp_path)
    chapter = add_chapter(conn, book, "Дроби", number="2")
    conn.execute("UPDATE chapter SET text = ? WHERE id = ?", ("старый текст", chapter))
    conn.execute(
        "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, ?, ?, ?)",
        (book, 14, "старая страница", NOW.isoformat()),
    )
    conn.execute("UPDATE textbook SET parse_status = 'done', pages_read = 200 WHERE id = ?", (book,))
    conn.commit()

    replacement = tmp_path / "другое.pdf"
    replacement.write_bytes(PDF_BYTES)
    attach_file(conn, book, replacement, tmp_path / "files", NOW)

    state = conn.execute(
        "SELECT parse_status, pages_read FROM textbook WHERE id = ?", (book,)
    ).fetchone()
    assert state["parse_status"] == "pending"
    assert state["pages_read"] == 0
    assert not list(conn.execute("SELECT 1 FROM book_page WHERE textbook_id = ?", (book,)))
    # Оглавление остаётся: его вводит человек, и оно верно для любого издания.
    kept = conn.execute("SELECT title, text FROM chapter WHERE id = ?", (chapter,)).fetchone()
    assert kept["title"] == "Дроби"
    assert kept["text"] is None


def test_replacing_a_file_drops_the_outline_that_came_from_it(
    conn, subject_id, tmp_path
):
    """Ручное оглавление и извлечённое из старого PDF — разные вещи.

    Код не различал их вовсе и объявлял всё оглавление «верным для любого
    издания». Для набранного человеком это правда, для вытащенного разбором —
    нет: там и названия, и номера принадлежат прежней вёрстке.
    """
    from app.textbooks.store import attach_file

    book, _ = _attached(conn, subject_id, tmp_path)
    by_hand = add_chapter(conn, book, "Дроби", number="2")
    from_file = add_chapter(conn, book, "Случайный заголовок скана", number="7")
    conn.execute("UPDATE chapter SET from_file = 1 WHERE id = ?", (from_file,))
    conn.commit()

    replacement = tmp_path / "другое-издание.pdf"
    replacement.write_bytes(PDF_BYTES)
    attach_file(conn, book, replacement, tmp_path / "files", NOW)

    left = {row["id"] for row in conn.execute("SELECT id FROM chapter")}
    assert by_hand in left
    assert from_file not in left


def test_a_chapter_with_history_survives_the_new_edition(conn, subject_id, tmp_path):
    """История занятий остаётся читаемой: ссылки в пустоту не заводим.

    Глава, на которую ссылается задача, тема или тест, не удаляется даже если
    её завёл разбор прежнего файла, — иначе `task.chapter_id` обнулялся бы, и
    прошлые разборы теряли тему.
    """
    from app.textbooks.store import attach_file
    from app.tutor.store import add_task

    book, _ = _attached(conn, subject_id, tmp_path)
    from_file = add_chapter(conn, book, "Дроби", number="7")
    conn.execute("UPDATE chapter SET from_file = 1 WHERE id = ?", (from_file,))
    conn.commit()
    add_task(conn, 1, "Задача по дробям", NOW, subject_id=subject_id, chapter_id=from_file)

    replacement = tmp_path / "другое-издание.pdf"
    replacement.write_bytes(PDF_BYTES)
    attach_file(conn, book, replacement, tmp_path / "files", NOW)

    assert conn.execute(
        "SELECT chapter_id FROM task ORDER BY id DESC LIMIT 1"
    ).fetchone()["chapter_id"] == from_file


def test_replacing_a_file_unconfirms_the_page_offset(conn, subject_id, tmp_path):
    """Смещение измерено по конкретной вёрстке, а не по книге вообще.

    У другого издания титульных листов бывает другое число, и прежнее число
    выдавать за проверенное нельзя: «с. 14» снова отдавала бы помощнику чужую
    страницу.
    """
    from app.textbooks.store import attach_file, offset_needs_recheck, set_page_offset

    book, _ = _attached(conn, subject_id, tmp_path)
    # Только что приложенный файл тревоги не поднимает: смещение и раньше было
    # непроверенной нулёвкой, и объявлять это новостью на каждой книге незачем.
    assert offset_needs_recheck(
        conn.execute("SELECT * FROM textbook WHERE id = ?", (book,)).fetchone()
    ) is False
    set_page_offset(conn, book, 2)

    replacement = tmp_path / "другое-издание.pdf"
    replacement.write_bytes(PDF_BYTES)
    attach_file(conn, book, replacement, tmp_path / "files", NOW)

    fresh = conn.execute("SELECT * FROM textbook WHERE id = ?", (book,)).fetchone()
    assert offset_needs_recheck(fresh) is True
    # Само число не сбрасывается: часто оно то же, и обнулять работу родителя
    # незачем — надо лишь подтвердить её на новом файле.
    assert fresh["page_offset"] == 2


def test_replacing_the_textbook_file_makes_the_companion_stale(
    conn, subject_id, tmp_path
):
    """Подтверждение тетради относилось к тому изданию учебника, что было.

    Заменить PDF можно, не тронув ни названия, ни авторов, ни ISBN, — и
    подтверждение оставалось свежим, хотя учебник стал другим.
    """
    from app.textbooks.store import (
        attach_file,
        companion_state,
        confirm_companion,
    )

    book, _ = _attached(conn, subject_id, tmp_path)
    workbook = add_textbook(conn, subject_id, "Рабочая тетрадь", kind="workbook")
    confirm_companion(conn, workbook, book, None)
    assert companion_state(
        conn, conn.execute("SELECT * FROM textbook WHERE id = ?", (workbook,)).fetchone()
    )["stale"] is False

    replacement = tmp_path / "другое-издание.pdf"
    replacement.write_bytes(PDF_BYTES)
    attach_file(conn, book, replacement, tmp_path / "files", NOW)

    state = companion_state(
        conn, conn.execute("SELECT * FROM textbook WHERE id = ?", (workbook,)).fetchone()
    )
    assert state["stale"] is True


def test_an_ordinary_pdf_also_gets_its_pages(conn, subject_id, tmp_path, monkeypatch):
    """«с. 14» должна работать после любого разбора, а не только после OCR.

    `book_page` наполняло одно распознавание: обычный PDF с текстовым слоем
    получал статус `done`, а поиск текста страницы возвращал `None`.
    """
    from app.textbooks import pdf as pdf_module
    from app.textbooks.store import parse_file
    from app.tutor.store import page_text_for

    book, attached = _attached(conn, subject_id, tmp_path)
    pages = ["обложка", "титул"] + [f"страница {number}" * 20 for number in range(3, 20)]
    monkeypatch.setattr(pdf_module, "read_pages", lambda path: pages)

    parse_file(conn, book, NOW, source=attached)

    assert page_text_for(conn, book, "с. 14") == pages[13]


def test_the_printed_page_number_is_not_the_pdf_leaf(conn, subject_id, tmp_path, monkeypatch):
    """У скана обложка и титул сдвигают нумерацию — помощник брал соседний лист."""
    from app.textbooks import pdf as pdf_module
    from app.textbooks.store import parse_file, set_page_offset
    from app.tutor.store import page_text_for

    book, attached = _attached(conn, subject_id, tmp_path)
    pages = [f"лист {number}" * 20 for number in range(1, 20)]
    monkeypatch.setattr(pdf_module, "read_pages", lambda path: pages)
    parse_file(conn, book, NOW, source=attached)

    set_page_offset(conn, book, 2)

    assert page_text_for(conn, book, "с. 14") == "лист 16" * 20


def test_continued_book_takes_its_pages_along(conn, subject_id, tmp_path):
    """Главы и счётчики переезжали, а страницы оставались у исходной записи."""
    from app.textbooks.store import continue_book
    from app.tutor.store import page_text_for

    child = conn.execute("SELECT child_id FROM subject WHERE id = ?", (subject_id,)).fetchone()
    next_year = add_subject(conn, child["child_id"], "География", year=2027)
    book, _ = _attached(conn, subject_id, tmp_path, title="География 5—6")
    conn.execute(
        "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, ?, ?, ?)",
        (book, 14, "параграф про реки", NOW.isoformat()),
    )
    conn.commit()

    twin = continue_book(conn, book, next_year)

    assert page_text_for(conn, twin, "с. 14") == "параграф про реки"


def test_continued_book_drops_the_outline_of_the_old_file_too(conn, subject_id, tmp_path):
    """Копия получала все главы с `from_file = 0` — как набранные руками.

    И замена файла у продолженной книги оставляла главы прежнего издания: ровно
    тот отказ, который `from_file` устраняет у исходной записи.
    """
    from app.textbooks.store import attach_file, continue_book

    child = conn.execute("SELECT child_id FROM subject WHERE id = ?", (subject_id,)).fetchone()
    next_year = add_subject(conn, child["child_id"], "География", year=2027)
    book, _ = _attached(conn, subject_id, tmp_path, title="География 5—6")
    add_chapter(conn, book, "Реки", number="2")
    from_file = add_chapter(conn, book, "Заголовок старой вёрстки", number="7")
    conn.execute("UPDATE chapter SET from_file = 1 WHERE id = ?", (from_file,))
    conn.commit()

    twin = continue_book(conn, book, next_year)
    replacement = tmp_path / "другое-издание.pdf"
    replacement.write_bytes(PDF_BYTES)
    attach_file(conn, twin, replacement, tmp_path / "files", NOW)

    left = [row["title"] for row in conn.execute(
        "SELECT title FROM chapter WHERE textbook_id = ?", (twin,)
    )]
    assert left == ["Реки"]


def test_a_hung_share_does_not_hang_the_upload(conn, subject_id, tmp_path, monkeypatch):
    """Копия PDF на шару шла без дедлайна, хотя CIFS умеет висеть бесконечно.

    Не успели — файл не приложен, прежний на месте, а недописанная копия стоит
    в очереди на стирание: поток может закончить её и позже.
    """
    import threading

    from app.textbooks import store as books

    book, kept = _attached(conn, subject_id, tmp_path)
    release = threading.Event()
    monkeypatch.setattr(books.shutil, "copyfile", lambda source, target: release.wait(5))
    monkeypatch.setattr(books, "COPY_DEADLINE_BASE", 0.05)

    replacement = tmp_path / "новое.pdf"
    replacement.write_bytes(PDF_BYTES)
    try:
        with pytest.raises(Invalid, match="не ответил"):
            books.attach_file(conn, book, replacement, tmp_path / "files", NOW)
    finally:
        release.set()

    assert conn.execute(
        "SELECT file_path FROM textbook WHERE id = ?", (book,)
    ).fetchone()["file_path"] == str(kept)
    queued = [row["path"] for row in conn.execute("SELECT path FROM pending_file_delete")]
    assert len(queued) == 1 and queued[0] != str(kept)


def test_a_two_page_text_pdf_is_not_called_a_scan():
    """Порог требовал трёх заполненных страниц от документа любой длины.

    Лист правил на одну-две страницы — тот самый, который проверка файла прямо
    разрешает, — объявлялся сканом и отправлялся на распознавание.
    """
    from app.textbooks.pdf import has_text_layer

    filled = "правило" * 40
    assert has_text_layer([filled, filled]) is True
    assert has_text_layer([filled]) is True
    assert has_text_layer(["", ""]) is False
    assert has_text_layer([]) is False


def test_a_parser_failure_leaves_its_traceback_in_the_log(
    conn, subject_id, tmp_path, monkeypatch, caplog
):
    """Ошибка в нашем разборщике выдавалась за повреждённый файл без следа.

    Родителю — по-прежнему «не разбирается», а в журнал — где именно упало:
    `split_into_chapters` — код проекта, и его `IndexError` иначе не отличить
    от битого PDF.
    """
    import logging

    from app.textbooks import pdf as pdf_module
    from app.textbooks.store import parse_file

    def broken(pages):
        raise IndexError("list index out of range")

    book, attached = _attached(conn, subject_id, tmp_path)
    monkeypatch.setattr(pdf_module, "read_pages", lambda path: ["текст"] * 3)
    monkeypatch.setattr(pdf_module, "split_into_chapters", broken)

    with caplog.at_level(logging.WARNING, logger="teacher.textbooks"):
        with pytest.raises(Invalid, match="IndexError"):
            parse_file(conn, book, NOW, source=attached)

    assert conn.execute(
        "SELECT parse_error FROM textbook WHERE id = ?", (book,)
    ).fetchone()["parse_error"] == "broken"
    logged = [record for record in caplog.records if record.name == "teacher.textbooks"]
    assert logged and logged[0].exc_info[0] is IndexError


def test_a_failed_parse_records_why(conn, subject_id, tmp_path):
    """Один статус `failed` ставился четырём разным бедам, а экран звал их сканом."""
    from app.textbooks.store import PARSE_ERRORS, parse_file

    book, attached = _attached(conn, subject_id, tmp_path)
    with pytest.raises(Invalid):
        parse_file(conn, book, NOW, source=attached)

    state = conn.execute(
        "SELECT parse_status, parse_error FROM textbook WHERE id = ?", (book,)
    ).fetchone()
    assert state["parse_status"] == "failed"
    assert state["parse_error"] == "scan"
    assert state["parse_error"] in PARSE_ERRORS
