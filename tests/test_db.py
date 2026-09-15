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


def test_rebuilding_the_message_table_keeps_the_history(tmp_path):
    """Миграция 013 пересобирает `message` — реплики обязаны пережить это.

    Пересборка нужна была ради роли `parent` в `CHECK`: к существующей колонке
    SQLite ограничение добавить не умеет. Операция необратимая, и проверять её
    надо на непустой таблице: на живой базе там вся история занятий.
    """
    import shutil

    from app.profile.store import add_child

    # Схема на момент до 013: миграции копируются, чтобы применить их отдельно.
    older = tmp_path / "before"
    older.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name >= "013":
            break
        shutil.copyfile(path, older / path.name)

    conn = connect(tmp_path / "t.db")
    migrate(conn, older)
    child = add_child(conn, "Ученик", grade=5, login="uch23", password="пароль-ученика", now=NOW)
    # Задача и разбор заводятся голым SQL, а не через store: схема здесь
    # старая, а store пишет колонки, которых в ней ещё нет. Проверяется
    # миграция, а не запись задачи.
    task = conn.execute(
        "INSERT INTO task (child_id, source, text, created_at) VALUES (?, 'text', ?, ?)",
        (child, "Задача", NOW.isoformat()),
    ).lastrowid
    session = conn.execute(
        "INSERT INTO session (child_id, task_id, stage, started_at) VALUES (?, ?, 1, ?)",
        (child, task, NOW.isoformat()),
    ).lastrowid
    conn.execute(
        "INSERT INTO message (session_id, role, content, created_at)"
        " VALUES (?, 'helper', 'Что известно в задаче?', ?)",
        (session, NOW.isoformat()),
    )
    conn.commit()

    applied = migrate(conn, MIGRATIONS)

    assert any(name.startswith("013") for name in applied)
    kept = conn.execute("SELECT session_id, role, content FROM message").fetchall()
    assert [row["content"] for row in kept] == ["Что известно в задаче?"]
    assert kept[0]["session_id"] == session, "реплика осталась привязана к разбору"

    # Ради чего всё затевалось: роль `parent` теперь допустима.
    conn.execute(
        "INSERT INTO message (session_id, role, content, created_at)"
        " VALUES (?, 'parent', 'Посмотри первое действие', ?)",
        (session, NOW.isoformat()),
    )
    conn.commit()
    # А каскад по разбору по-прежнему работает — внешний ключ пережил пересборку.
    conn.execute("DELETE FROM session WHERE id = ?", (session,))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM message").fetchone()[0] == 0


def test_pages_of_a_book_are_stored_per_page(client, conn_factory, accounts):
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", year=2026), "Тетрадь")
        conn.execute(
            "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, ?, ?, ?)",
            (book, 14, "Упражнение 5. Сложи числа.", "2026-09-15T08:00:00+00:00"),
        )
        conn.commit()

        # Повторное чтение той же страницы заменяет её, а не двоит.
        conn.execute(
            "INSERT OR REPLACE INTO book_page (textbook_id, number, text, read_at)"
            " VALUES (?, ?, ?, ?)",
            (book, 14, "Упражнение 5. Сложи числа быстрее.", "2026-09-15T09:00:00+00:00"),
        )
        conn.commit()
        rows = list(conn.execute("SELECT * FROM book_page WHERE textbook_id = ?", (book,)))

    assert len(rows) == 1
    assert rows[0]["text"].endswith("быстрее.")
