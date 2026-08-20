from pathlib import Path

from app.db import connect, migrate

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
