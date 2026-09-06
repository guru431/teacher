from datetime import UTC, datetime
from pathlib import Path

from app.db import connect, migrate

# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def test_migrate_applies_files_once(tmp_path):
    conn = connect(tmp_path / "t.db")

    first = migrate(conn, MIGRATIONS)
    second = migrate(conn, MIGRATIONS)

    assert "001_foundation.sql" in first
    assert second == []


def test_migrate_creates_child_table(tmp_path):
    conn = connect(tmp_path / "t.db")
    migrate(conn, MIGRATIONS)

    names = {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}

    assert {"account", "child", "teacher", "subject", "textbook", "chapter"} <= names


def test_deleted_rows_do_not_stay_in_the_file(tmp_path):
    """docs/data-lifecycle.md обещает родителю, что удаление удаляет.

    Без `secure_delete` SQLite оставляет содержимое строки в освободившейся
    странице: удалённое имя ребёнка читается из файла обычным просмотрщиком до
    ближайшего VACUUM.
    """
    from app.profile.store import add_child

    database = tmp_path / "t.db"
    conn = connect(database)
    migrate(conn, MIGRATIONS)
    child = add_child(conn, "Иннокентий", grade=5, login="uch21", password="пароль-ученика", now=NOW)
    conn.execute("DELETE FROM child WHERE id = ?", (child,))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()

    assert "Иннокентий".encode() not in database.read_bytes()


def test_foreign_keys_enforced(tmp_path):
    import sqlite3

    conn = connect(tmp_path / "t.db")
    migrate(conn, MIGRATIONS)

    try:
        conn.execute(
            "INSERT INTO subject (child_id, name, year) VALUES (999, 'Математика', 2026)"
        )
    except sqlite3.IntegrityError:
        return
    raise AssertionError("внешний ключ не проверяется")
