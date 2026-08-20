"""Эксплуатация: кэш страниц, готовность и резервные копии."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.backup import BackupBroken, backup_database, verify_backup
from app.db import connect, migrate
from app.health import readiness_problems
from app.profile.store import add_child

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
STAMP = datetime(2026, 8, 20, 3, 0, tzinfo=UTC)


def test_pages_with_children_are_never_cached(client, parent_login):
    """Выход удаляет cookie, но не сохранённый в браузере HTML с именами."""
    parent_login()

    for path in ("/", "/parent/children", "/child/1"):
        assert client.get(path).headers["cache-control"] == "private, no-store", path


def test_login_page_is_not_cached_either(client):
    assert client.get("/login").headers["cache-control"] == "private, no-store"


def test_static_is_versioned_and_cacheable(client):
    """Долгий кэш безопасен только потому, что ссылка меняется вместе с файлом."""
    page = client.get("/login")
    style = client.get("/static/app.css")

    assert "app.css?v=" in page.text
    assert "max-age=31536000" in style.headers["cache-control"]


def test_ready_is_green_on_a_healthy_service(client):
    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "problems": []}


def test_ready_notices_a_broken_database(client, settings_env):
    """/health отвечает 200 и с нечитаемой базой — этим он и бесполезен."""
    broken = settings_env / "нет-такого-каталога" / "teacher.db"

    problems = readiness_problems(broken, settings_env / "files", MIGRATIONS)

    assert "database" in problems


def test_ready_notices_missing_migrations(client, settings_env, tmp_path):
    fresh = tmp_path / "fresh.db"
    conn = connect(fresh)
    migrate(conn, MIGRATIONS)
    conn.execute("DELETE FROM schema_migrations WHERE name = '002_invariants.sql'")
    conn.commit()
    conn.close()

    assert "migrations" in readiness_problems(fresh, settings_env / "files", MIGRATIONS)


def test_ready_says_nothing_about_paths(client):
    """Роут анонимный: наружу уходят названия проверок, а не устройство хоста."""
    body = client.get("/ready").text

    assert "/" not in body.replace("/ready", "")


def test_backup_is_a_readable_copy_with_the_same_data(tmp_path):
    source = tmp_path / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    add_child(conn, "Миша", grade=5)
    conn.close()

    copy_path = backup_database(source, tmp_path / "backups", STAMP)

    assert copy_path.name == "teacher-20260820-030000.db"
    assert verify_backup(copy_path) == len(list(MIGRATIONS.glob("*.sql")))
    restored = connect(copy_path)
    assert restored.execute("SELECT name FROM child").fetchone()["name"] == "Миша"
    restored.close()


def test_backup_keeps_only_recent_copies(tmp_path):
    source = tmp_path / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    conn.close()
    dest = tmp_path / "backups"

    for day in range(1, 6):
        backup_database(source, dest, STAMP.replace(day=day), keep=3)

    assert sorted(path.name for path in dest.glob("teacher-*.db")) == [
        "teacher-20260803-030000.db",
        "teacher-20260804-030000.db",
        "teacher-20260805-030000.db",
    ]


def test_backup_never_opens_sqlite_in_the_destination(tmp_path, monkeypatch):
    """На шаре блокировки SQLite не работают: прямая запись туда повисает.

    Копия собирается и проверяется рядом с базой, на локальном диске, а на
    место уходит готовым файлом. Проверяется именно это: ни одно соединение
    SQLite не открывается по пути внутри каталога назначения.
    """
    import sqlite3 as sqlite_module

    source = tmp_path / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    conn.close()
    dest = tmp_path / "share"
    opened: list[str] = []
    real_connect = sqlite_module.connect

    def spy(target, *args, **kwargs):
        opened.append(str(target))
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite_module, "connect", spy)
    backup_database(source, dest, STAMP)

    assert not [path for path in opened if str(dest) in path], f"SQLite открыт на «шаре»: {opened}"


def test_unreadable_copy_is_rejected(tmp_path):
    """«Копия», которую никто ни разу не открывал, — это не копия."""
    fake = tmp_path / "teacher-20260820-030000.db"
    fake.write_bytes(b"not a database at all")

    with pytest.raises(BackupBroken):
        verify_backup(fake)


def test_migration_makes_a_copy_before_touching_a_filled_database(tmp_path):
    database = tmp_path / "teacher.db"
    conn = connect(database)
    conn.execute(
        "CREATE TABLE schema_migrations (name TEXT PRIMARY KEY,"
        " applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.executescript((MIGRATIONS / "001_foundation.sql").read_text(encoding="utf-8"))
    conn.execute("INSERT INTO schema_migrations (name) VALUES ('001_foundation.sql')")
    conn.commit()
    add_child(conn, "Миша", grade=5)

    fresh = migrate(conn, MIGRATIONS, backup_dir=tmp_path / "backups")

    # Список не зашит: он растёт с каждой новой миграцией, а проверяется здесь
    # именно копия, сделанная до первой применяемой.
    expected = sorted(path.name for path in MIGRATIONS.glob("*.sql"))[1:]
    assert fresh == expected
    saved = tmp_path / "backups" / f"before-{expected[0]}.db"
    assert verify_backup(saved) == 1


def test_failed_migration_leaves_no_half_applied_schema(tmp_path):
    """Миграция из пяти операторов, упавшая на третьем, — схема ниоткуда."""
    broken = tmp_path / "migrations"
    broken.mkdir()
    (broken / "001_ok.sql").write_text("CREATE TABLE a (id INTEGER);", encoding="utf-8")
    (broken / "002_broken.sql").write_text(
        "CREATE TABLE b (id INTEGER);\nCREATE TABLE b (id INTEGER);", encoding="utf-8"
    )
    conn = connect(tmp_path / "t.db")

    with pytest.raises(Exception):
        migrate(conn, broken)

    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    applied = {row["name"] for row in conn.execute("SELECT name FROM schema_migrations")}

    assert "b" not in tables, "половина упавшей миграции осталась в схеме"
    assert applied == {"001_ok.sql"}
