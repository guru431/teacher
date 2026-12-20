from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.db import connect, migrate
from app.profile.store import (
    add_child,
    add_subject,
    add_teacher,
    list_children,
    list_subjects,
    set_motivation_mode,
)

# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "t.db")
    migrate(connection, MIGRATIONS)
    return connection


def test_add_and_list_children(conn):
    add_child(conn, "Старший", grade=5, login="uch83", password="пароль-ученика", now=NOW)
    add_child(conn, "Младший", grade=1, login="uch82", password="пароль-ученика", now=NOW)

    children = list_children(conn)

    assert [row["name"] for row in children] == ["Старший", "Младший"]
    assert children[0]["motivation_mode"] == "calm"


def test_subject_joins_teacher_name(conn):
    child_id = add_child(conn, "Старший", grade=5, login="uch84", password="пароль-ученика", now=NOW)
    teacher_id = add_teacher(conn, "Иванова Мария Петровна", short_name="М. П.")
    add_subject(conn, child_id, "Математика", year=2026, teacher_id=teacher_id)

    subjects = list_subjects(conn, child_id)

    assert subjects[0]["name"] == "Математика"
    assert subjects[0]["teacher_name"] == "Иванова Мария Петровна"


def test_subject_without_teacher_is_allowed(conn):
    child_id = add_child(conn, "Младший", grade=1, login="uch83", password="пароль-ученика", now=NOW)
    add_subject(conn, child_id, "Окружающий мир", year=2026)

    assert list_subjects(conn, child_id)[0]["teacher_name"] is None


def test_set_motivation_mode_rejects_unknown_value(conn):
    """Именно `Invalid`: режим приходит формой, и это 400, а не пятисотка.

    `ValueError` ни в один обработчик main.py не входит — родитель получал
    страницу «что-то сломалось» вместо понятного текста, в отличие от соседних
    сеттеров того же экрана.
    """
    from app.errors import Invalid

    child_id = add_child(conn, "Старший", grade=5, login="uch85", password="пароль-ученика", now=NOW)

    with pytest.raises(Invalid):
        set_motivation_mode(conn, child_id, "arcade")


def test_set_motivation_mode_for_a_missing_child_is_not_found(conn):
    """Соседние сеттеры отвечают 404, а этот молча «успевал» на пустом месте."""
    from app.errors import NotFound

    with pytest.raises(NotFound):
        set_motivation_mode(conn, 999, "calm")
