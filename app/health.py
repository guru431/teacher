"""Проверка готовности: работает ли то, без чего сервис бесполезен.

`/health` отвечает 200, даже когда БД не открывается: он не ходит в базу и по
замыслу дёшев. Именно поэтому внешний монитор считал сервис здоровым при
неверных правах на `data/` — симптом, отдельно описанный в `deploy/install.md`.
Здесь проверки, которые действительно трогают ресурсы; наружу уходят только
названия проверок, без путей и текста ошибок.

Всё, что трогает CIFS, идёт через `with_deadline`. Проект уже знал, что
недоступная шара умеет висеть бесконечно (`app/backup.py`, `deploy/sync.sh`,
`TimeoutStartSec` у backup-юнита), но в запросном пути тот же IO шёл без
ограничения: `/ready` опрашивает монитор, Apache держит соединение до
`timeout=300`, и повисшие пробы съедали бы пул воркера — вместе с экранами,
которым шара не нужна вовсе.
"""

import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

from app.backup import PREFIX, SUFFIX
from app.db import connect

WRITE_PROBE = ".teacher-write-probe"
# Здоровая шара отвечает за единицы миллисекунд; две секунды — это уже отказ.
SHARE_TIMEOUT = 2.0
# Двое суток, а не сутки: один пропущенный ночной прогон — ещё не авария, а
# вот двое подряд означают, что таймер не отрабатывает или шара недоступна.
BACKUP_MAX_AGE_HOURS = 48

T = TypeVar("T")

_probes_lock = threading.Lock()
_probes_in_flight: dict[str, threading.Thread] = {}


def with_deadline(name: str, work: Callable[[], T], fallback: T) -> T:
    """Выполнить пробу в отдельном потоке и не ждать её дольше SHARE_TIMEOUT.

    Поток, повисший в ядре на CIFS, не убить — поэтому пока прежняя проба с тем
    же именем жива, новая не запускается: `/ready` опрашивают регулярно, и
    каждый опрос добавлял бы ещё один вечный поток.
    """
    answer = [fallback]

    def run() -> None:
        try:
            answer[0] = work()
        except OSError:
            answer[0] = fallback
        finally:
            with _probes_lock:
                if _probes_in_flight.get(name) is thread:
                    del _probes_in_flight[name]

    with _probes_lock:
        hung = _probes_in_flight.get(name)
        if hung is not None and hung.is_alive():
            return fallback
        thread = threading.Thread(target=run, daemon=True, name=f"teacher-probe-{name}")
        _probes_in_flight[name] = thread

    thread.start()
    thread.join(SHARE_TIMEOUT)
    return fallback if thread.is_alive() else answer[0]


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


def _write_probe(files_root: Path) -> str | None:
    probe = files_root / WRITE_PROBE
    try:
        files_root.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"")
        probe.unlink()
    except OSError:
        return "files"
    return None


def _files_problem(files_root: Path) -> str | None:
    return with_deadline("files", lambda: _write_probe(files_root), "files")


def _read_backup_state(backup_dir: Path, moment: datetime) -> tuple[int, int | None]:
    copies = sorted(backup_dir.glob(f"{PREFIX}*{SUFFIX}")) if backup_dir.exists() else []
    if not copies:
        return 0, None
    made = datetime.fromtimestamp(copies[-1].stat().st_mtime, tz=UTC)
    return len(copies), int((moment - made).total_seconds() // 3600)


def backup_state(backup_dir: Path, moment: datetime) -> tuple[int, int | None] | None:
    """(сколько копий, возраст свежайшей в часах). None — шара не ответила.

    Каталог копий лежит на той же CIFS-шаре, что и файлы, поэтому его читает
    та же проба с ограниченным ожиданием, а не голый `glob` в обработчике.
    """
    return with_deadline("backup", lambda: _read_backup_state(backup_dir, moment), None)


def _backup_problem(backup_dir: Path, moment: datetime) -> str | None:
    """Протухшая копия — неисправность, а не мелочь на экране родителя.

    База — единственный экземпляр семейных данных. Копия может тихо не
    делаться неделями (шара недоступна в 03:30, таймер не пережил ребут), и
    раньше это было видно, только если родитель сам откроет «Систему».
    Монитор уже опрашивает `/ready` — алерт приходит без нового канала.
    """
    state = backup_state(backup_dir, moment)
    if state is None:
        return "backup"
    count, age_hours = state
    if not count or age_hours is None or age_hours > BACKUP_MAX_AGE_HOURS:
        return "backup"
    return None


def readiness_problems(
    db_path: Path,
    files_root: Path,
    migrations_dir: Path,
    *,
    backup_dir: Path,
    moment: datetime,
) -> list[str]:
    """Список неисправных контуров. Пустой список — сервис готов принимать людей."""
    problems = [
        _database_problem(db_path, migrations_dir),
        _files_problem(files_root),
        _backup_problem(backup_dir, moment),
    ]
    return [problem for problem in problems if problem]
