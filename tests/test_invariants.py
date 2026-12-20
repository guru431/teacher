"""Инварианты держит база, а не порядок строк в конкретной функции Python."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.accounts import create_account
from app.db import connect, migrate
from app.profile.store import add_child, add_subject
from app.textbooks.store import add_chapter, add_textbook

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "t.db")
    migrate(connection, MIGRATIONS)
    return connection


def test_child_cannot_get_a_second_login(conn):
    """«У каждого свой логин» — иначе непонятно, чей вход отзывать.

    Первый вход появляется вместе с учеником, поэтому вторым здесь оказывается
    уже любая попытка добавить ему ещё один.
    """
    child_id = add_child(conn, "Миша", grade=5, login="misha", password="пароль", now=NOW)

    with pytest.raises(sqlite3.IntegrityError):
        create_account(conn, "misha2", "пароль", role="child", child_id=child_id, now=NOW)


def test_two_current_chapters_are_impossible(conn):
    child_id = add_child(conn, "Миша", grade=5, login="uch32", password="пароль-ученика", now=NOW)
    subject_id = add_subject(conn, child_id, "Математика", year=2026)
    book = add_textbook(conn, subject_id, "Математика 5")
    first = add_chapter(conn, book, "Глава 1")
    add_chapter(conn, book, "Глава 2")

    conn.execute("UPDATE chapter SET is_current = 1 WHERE id = ?", (first,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE chapter SET is_current = 1 WHERE textbook_id = ?", (book,))


def test_boolean_flags_reject_other_values(conn):
    child_id = add_child(conn, "Миша", grade=5, login="uch33", password="пароль-ученика", now=NOW)

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE child SET tts_enabled = 7 WHERE id = ?", (child_id,))


def test_parents_have_no_child_and_do_not_collide(conn):
    """Частичный индекс не должен запрещать вторую родительскую запись."""
    create_account(conn, "mama", "пароль родителя", role="parent", child_id=None, now=NOW)
    create_account(conn, "papa", "пароль родителя", role="parent", child_id=None, now=NOW)

    assert conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"] == 2
