import sqlite3
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from app.clock import local_datetime, local_day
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


def plural(count: int, one: str, few: str, many: str) -> str:
    """«1 реплика», «2 реплики», «5 реплик» — число со словом в нужной форме.

    На экране разборов стояло «1 реплик»: подставлять единственную форму
    незачем, а склонение в шаблоне не выразить условием без нечитаемой
    лесенки `if`.
    """
    tail, hundred = count % 10, count % 100
    if tail == 1 and hundred != 11:
        word = one
    elif 2 <= tail <= 4 and not 12 <= hundred <= 14:
        word = few
    else:
        word = many
    return f"{count} {word}"


def template_globals() -> dict[str, object]:
    """Значения, доступные всем шаблонам. base — префикс Apache (на teacher.example.com пустой)."""
    return {
        "base": get_settings().base_path,
        "static_version": static_version(),
        "plural": plural,
        "local_date": local_day,
        "local_datetime": local_datetime,
    }
