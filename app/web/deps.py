import sqlite3
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from app.config import get_settings
from app.db import connect

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
STATIC_DIR = Path(__file__).parent / "static"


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


@lru_cache
def static_version() -> str:
    """Метка версии статики для `?v=` — считается один раз при старте.

    Без неё файл со стилями нельзя кэшировать надолго: браузер оставил бы у
    себя старый `app.css`. С меткой ссылка меняется вместе с файлом, поэтому
    статике можно отдавать `immutable`, а страницам — `no-store`.
    """
    newest = max(
        (path.stat().st_mtime_ns for path in STATIC_DIR.rglob("*") if path.is_file()),
        default=0,
    )
    return format(newest, "x")[-10:]


def template_globals() -> dict[str, str]:
    """Значения, доступные всем шаблонам. base — префикс Apache (/teacher)."""
    return {"base": get_settings().base_path, "static_version": static_version()}
