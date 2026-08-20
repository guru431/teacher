import sqlite3
from collections.abc import Iterator
from pathlib import Path

from app.config import get_settings
from app.db import connect

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


def get_conn() -> Iterator[sqlite3.Connection]:
    """Соединение на один запрос. Миграции здесь НЕ применяются.

    migrate() на каждом запросе — гонка: два параллельных первых запроса оба
    видят пустую schema_migrations и второй падает на «table already exists».
    Миграции прогоняются один раз при старте, в create_app().
    """
    conn = connect(get_settings().db_path)
    try:
        yield conn
    finally:
        conn.close()


def template_globals() -> dict[str, str]:
    """Значения, доступные всем шаблонам. base — префикс Apache (/teacher)."""
    return {"base": get_settings().base_path}
