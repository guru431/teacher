from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.db import connect, migrate
from app.profile.store import add_child, add_subject
from app.textbooks.store import (
    add_chapter,
    add_textbook,
    get_current_chapter,
    list_textbooks,
    set_current_chapter,
)

# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "t.db")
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
        scan.write_bytes(b"%PDF-1.4")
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
