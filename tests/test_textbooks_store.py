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
