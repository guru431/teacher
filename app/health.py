"""Проверка готовности: работает ли то, без чего сервис бесполезен.

`/health` отвечает 200, даже когда БД не открывается: он не ходит в базу и по
замыслу дёшев. Именно поэтому внешний монитор считал сервис здоровым при
неверных правах на `data/` — симптом, отдельно описанный в `deploy/install.md`.
Здесь проверки, которые действительно трогают ресурсы; наружу уходят только
названия проверок, без путей и текста ошибок.
"""

import sqlite3
from pathlib import Path

from app.db import connect

WRITE_PROBE = ".teacher-write-probe"


def _database_problem(db_path: Path, migrations_dir: Path) -> str | None:
    try:
        conn = connect(db_path)
    except sqlite3.Error:
        return "database"
    try:
        conn.execute("SELECT 1").fetchone()
        applied = {row["name"] for row in conn.execute("SELECT name FROM schema_migrations")}
    except sqlite3.Error:
        return "database"
    finally:
        conn.close()

    expected = {path.name for path in migrations_dir.glob("*.sql")}
    # Миграции применяются при старте: расхождение означает, что процесс
    # работает на коде новее собственной схемы — данные не потеряны, но запросы
    # к новым таблицам упадут.
    return "migrations" if expected - applied else None


def _files_problem(files_root: Path) -> str | None:
    probe = files_root / WRITE_PROBE
    try:
        files_root.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"")
        probe.unlink()
    except OSError:
        return "files"
    return None


def readiness_problems(
    db_path: Path, files_root: Path, migrations_dir: Path
) -> list[str]:
    """Список неисправных контуров. Пустой список — сервис готов принимать людей."""
    problems = [
        _database_problem(db_path, migrations_dir),
        _files_problem(files_root),
    ]
    return [problem for problem in problems if problem]
