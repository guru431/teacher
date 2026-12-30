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

import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import TypeAlias, TypeVar

from app.backup import check_backup_directory, stamp_of

# (сколько копий, возраст свежайшей в часах)
BackupState: TypeAlias = tuple[int, float | None]

WRITE_PROBE = ".teacher-write-probe"
# Здоровая шара отвечает за единицы миллисекунд; две секунды — это уже отказ.
SHARE_TIMEOUT = 2.0
# Двое суток, а не сутки: один пропущенный ночной прогон — ещё не авария, а
# вот двое подряд означают, что таймер не отрабатывает или шара недоступна.
BACKUP_MAX_AGE_HOURS = 48

T = TypeVar("T")
logger = logging.getLogger(__name__)

_probes_lock = threading.Lock()
# имя → (поток, срок по `monotonic`, до которого его ждёт запустивший запрос)
_probes_in_flight: dict[str, tuple[threading.Thread, float]] = {}


def with_deadline(
    name: str, work: Callable[[], T], fallback: T, *, timeout: float | None = None
) -> T:
    """Выполнить пробу в отдельном потоке и не ждать её дольше `timeout`.

    Поток, повисший в ядре на CIFS, не убить — поэтому пока прежняя проба с тем
    же именем висит, новая не запускается: `/ready` опрашивают регулярно, и
    каждый опрос добавлял бы ещё один вечный поток.

    «Жива» ещё не значит «висит». Прежде отказ получал любой, кто пришёл, пока
    чужая проба с тем же именем просто работала: просмотрщик PDF шлёт несколько
    Range-запросов разом, и второй получал «файл книги недоступен» при
    исправной шаре, а совпавшие опрос монитора и экран «Система» давали 503.
    Проба, чей срок ещё не вышел, — работающая: её дожидаются и запускают свою.
    Срок вышел — шара висит, и отказ приходит сразу, как и раньше.

    Поэтому всего вызов ждёт до двух сроков: чужую пробу в пределах её срока и
    свою целиком. Делить один срок на двоих нельзя: на медленной, но живой шаре
    своей пробе доставался бы остаток после чужой, и вернулся бы тот самый
    отказ при исправной шаре. Для `/ready` это до восьми секунд на две пробы —
    монитор ждёт двадцать.

    Без `timeout` — `SHARE_TIMEOUT`, прочитанный в момент вызова, а не
    значением по умолчанию: то связалось бы при импорте. Двух секунд хватает
    пробе, но не копии учебника в двести мегабайт: там срок считается от
    размера (`app.textbooks.store.attach_file`).
    """
    limit = SHARE_TIMEOUT if timeout is None else timeout
    answer = [fallback]

    def run() -> None:
        try:
            answer[0] = work()
        except OSError:
            pass
        except Exception:
            logger.exception("Ошибка фоновой операции %s", name)
        finally:
            with _probes_lock:
                if _probes_in_flight.get(name, (None,))[0] is thread:
                    del _probes_in_flight[name]

    # Чужую пробу ждём не дольше, чем ждали бы свою.
    patience = monotonic() + limit
    while True:
        with _probes_lock:
            running = _probes_in_flight.get(name)
            if running is None or not running[0].is_alive():
                thread = threading.Thread(
                    target=run, daemon=True, name=f"teacher-probe-{name}"
                )
                _probes_in_flight[name] = (thread, monotonic() + limit)
                thread.start()
                break
        neighbour, due = running
        left = min(due, patience) - monotonic()
        if left <= 0:
            return fallback
        neighbour.join(left)

    thread.join(limit)
    return fallback if thread.is_alive() else answer[0]


def _database_problem(db_path: Path, migrations_dir: Path) -> str | None:
    try:
        # mode=rw не создаёт БД. SQLite может всё же открыть файлы WAL в
        # read-only режиме, поэтому проверяем запись на обоих уровнях.
        os.close(os.open(db_path, os.O_RDWR))
        conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=rw", uri=True, timeout=0.25)
    except (OSError, sqlite3.Error):
        return "database"
    try:
        applied = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
        conn.execute("UPDATE schema_migrations SET name = name WHERE 0")
    except sqlite3.Error:
        return "database"
    finally:
        conn.close()

    try:
        expected = set()
        for path in migrations_dir.iterdir():
            if path.suffix == ".sql":
                with path.open("rb") as migration:
                    if not migration.read(1):
                        return "migrations"
                expected.add(path.name)
    except OSError:
        return "migrations"
    return "migrations" if not expected or expected != applied else None


def _write_probe(files_root: Path) -> str | None:
    """Проба наблюдает, а не готовит: каталога нет — это неисправность контура.

    Раньше здесь стоял `mkdir(parents=True)`, и опечатка в `TEACHER_FILES_ROOT`
    молча создавала чужой каталог на шаре, после чего проба отчитывалась «files
    в порядке». Каталог заводится один раз руками, с проверкой записи от `teacher`
    (deploy/install.md).
    """
    probe = files_root / WRITE_PROBE
    try:
        probe.write_bytes(b"")
        probe.unlink()
    except OSError:
        return "files"
    return None


def _files_problem(files_root: Path) -> str | None:
    return with_deadline("files", lambda: _write_probe(files_root), "files")


def _read_backup_state(backup_dir: Path, moment: datetime) -> BackupState:
    """Возраст считается по метке в имени копии, а не по mtime файла.

    Каталог копий лежит на CIFS: mtime там ставит файловый сервер своими часами, а метку
    в имени пишет debian через `clock.now()`. Расхождение часов давало то
    «сделана −3 ч назад» на экране родителя, то 503 с контуром `backup` при
    свежей копии. Метку уже разбирает `_prune`, и файлы без разборной метки он
    так же не трогает — здесь тот же разбор, а не второй способ читать тот же
    каталог.
    """
    try:
        check_backup_directory(backup_dir)
        found = list(backup_dir.iterdir())
    except FileNotFoundError:
        return 0, None
    stamps = sorted(stamp for path in found if (stamp := stamp_of(path)) is not None and path.is_file())
    if not stamps:
        return 0, None
    return len(stamps), (moment - stamps[-1]).total_seconds() / 3600


def backup_state(backup_dir: Path, moment: datetime) -> BackupState | None:
    """(сколько копий, возраст свежайшей в часах). None — шара не ответила.

    Каталог копий лежит на той же CIFS-шаре, что и файлы, поэтому его читает
    та же проба с ограниченным ожиданием, а не голый `glob` в обработчике.
    """
    return with_deadline("backup", lambda: _read_backup_state(backup_dir, moment), None)


def _backup_problem(backup: BackupState | None) -> str | None:
    """Протухшая копия — неисправность, а не мелочь на экране родителя.

    База — единственный экземпляр семейных данных. Копия может тихо не
    делаться неделями (шара недоступна в 03:30, таймер не пережил ребут), и
    раньше это было видно, только если родитель сам откроет «Систему».
    Монитор уже опрашивает `/ready` — алерт приходит без нового канала.
    """
    if backup is None:
        return "backup"
    count, age_hours = backup
    if not count or age_hours is None or age_hours > BACKUP_MAX_AGE_HOURS:
        return "backup"
    return None


def readiness_problems(
    db_path: Path,
    files_root: Path,
    migrations_dir: Path,
    *,
    backup: BackupState | None,
) -> list[str]:
    """Список неисправных контуров. Пустой список — сервис готов принимать людей.

    Состояние копий передаётся готовым, а не читается здесь: экрану «Система»
    оно нужно и само по себе, а каждое чтение — это `glob` по CIFS и до
    `SHARE_TIMEOUT` ожидания. Раньше экран опрашивал шару дважды на одно
    открытие.
    """
    problems = [
        _database_problem(db_path, migrations_dir),
        _files_problem(files_root),
        _backup_problem(backup),
    ]
    return [problem for problem in problems if problem]
