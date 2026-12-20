"""Резервные копии базы. Единственная копия семейных данных живёт на диске ВМ.

Копируется не файлом: `cp teacher.db` при включённом WAL и одновременной
записи даёт копию, которая открывается, но содержит половину транзакции.
`sqlite3.Connection.backup()` — штатный online-backup: он согласован даже под
нагрузкой и не останавливает сервис.

**SQLite ничего не пишет на шару.** Копия собирается и проверяется на локальном
диске, рядом с исходной базой, и только готовый файл переносится на CIFS
обычным копированием — одним последовательным потоком, который шара как раз
любит. Прямая запись backup API на `/mnt/storage` повисла намертво: файл
`.part` остался нулевым, процесс не завершился, выкладка встала (2026-08-20).
Причина та же, по которой сама база лежит на локальном диске: блокировки
SQLite на CIFS не работают.

Готовый файл сначала кладётся как `.part` и лишь потом переименовывается:
недописанный файл никогда не выглядит как готовая копия. Имя этого рабочего
файла — своё у каждого вызова: ночной таймер и копия перед выкладкой независимы
и могут сойтись в одну секунду, а с общим `.part` две разные копии писались бы
в один файл, и на месте оказалась бы их смесь. Проверка на смесь не сработает:
каждый вызов проверяет СВОЙ файл на локальном диске, до переноса.
"""

import logging
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from app.db import connect

log = logging.getLogger("teacher.backup")

PREFIX = "teacher-"
SUFFIX = ".db"
STAMP_FORMAT = "%Y%m%d-%H%M%S"
DEFAULT_KEEP_DAYS = 14


class BackupBroken(RuntimeError):
    """Копия не прошла проверку — восстанавливать по ней нельзя."""


def verify_backup(path: Path) -> int:
    """Проверить копию и вернуть число применённых миграций.

    Проверяется именно открытие и `integrity_check`, а не размер файла:
    «резервная копия», которую никто ни разу не открывал, — это не копия.
    """
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        verdict = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if verdict != "ok":
            raise BackupBroken(f"{path.name}: integrity_check вернул «{verdict}»")
        applied = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    except sqlite3.DatabaseError as error:
        raise BackupBroken(f"{path.name}: копия не открывается ({error})") from error
    finally:
        conn.close()
    if not applied:
        raise BackupBroken(f"{path.name}: в копии нет ни одной применённой миграции")
    return int(applied)


STAMP_LENGTH = len("20260913-101500")


def stamp_of(path: Path) -> datetime | None:
    """Дата из имени копии. None — имя не наше, такой файл трогать нельзя.

    Разбирается ровно метка после префикса, а хвост за ней игнорируется:
    страховочная копия перед миграцией называется
    `teacher-20260913-101500-before-014_findings.sql.db` — по этому хвосту
    человек и понимает, что это, а живёт она по тому же сроку, что остальные.
    """
    if not path.name.startswith(PREFIX) or not path.name.endswith(SUFFIX):
        return None
    try:
        moment = datetime.strptime(
            path.name[len(PREFIX) : len(PREFIX) + STAMP_LENGTH], STAMP_FORMAT
        )
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC)


def _prune(dest_dir: Path, keep_days: int, now: datetime) -> list[Path]:
    """Удалить копии старше keep_days суток.

    Считается возраст, а не число файлов. Копия делается и ежедневно, и перед
    каждой выкладкой, в один и тот же каталог с одним префиксом: при счёте по
    количеству день с пятью выкладками вытеснял пять дней истории, и «14 копий»
    означало не две недели, а пару дней. Ошибка в данных, замеченная через
    неделю, оставалась без единой копии старше себя.

    Самая свежая копия не удаляется никогда: даже протухшая копия лучше, чем
    пустой каталог, а её возраст видно и на экране «Система», и в /ready.

    Не удалившийся файл уборку не роняет: она идёт после готовой копии, и
    мигнувшая на `unlink` шара объявляла провалом уже лежащую на месте копию —
    ночному таймеру и `sync.sh`, который из-за этого бросал выкладку. Файл
    уберёт следующая уборка.
    """
    if keep_days < 0:
        raise ValueError("keep_days must be non-negative")
    if keep_days == 0:
        return []
    copies = sorted(
        (made, path) for path in dest_dir.glob(f"{PREFIX}*{SUFFIX}")
        if (made := stamp_of(path)) is not None and path.is_file()
    )
    edge = now - timedelta(days=keep_days)
    removed = []
    for made, path in copies[:-1]:
        if made >= edge:
            continue
        try:
            path.unlink()
        except OSError as error:
            log.warning("старая копия %s не удалилась (%s)", path.name, type(error).__name__)
            continue
        removed.append(path)
    return removed


def backup_database(
    db_path: Path,
    dest_dir: Path,
    stamp: datetime,
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
    label: str | None = None,
) -> Path:
    """Сделать проверенную копию и вернуть путь к ней.

    `label` — человеческий хвост в имени («перед миграцией такой-то»). Имя всё
    равно начинается с метки времени, и уборка по сроку видит эту копию так же,
    как ежедневную. Прежде страховочные копии назывались `before-<миграция>.db`
    и не попадали ни под один глоб: они хранили удалённые имена и реплики
    бессрочно, хотя экран обещает родителю две недели.
    """
    if keep_days < 0:
        raise ValueError("keep_days must be non-negative")
    dest_dir.mkdir(parents=True, exist_ok=True)
    tail = f"-{label}" if label else ""
    target = dest_dir / f"{PREFIX}{stamp.strftime(STAMP_FORMAT)}{tail}{SUFFIX}"
    # Рабочее имя — своё у каждого вызова (см. шапку модуля). Уборка по сроку
    # его не видит: она ходит по `teacher-*.db`, а этот файл кончается на `.part`.
    partial = target.with_name(f"{target.name}.{uuid4().hex[:8]}.part")

    try:
        # Рабочий каталог — рядом с базой, то есть заведомо на локальном диске:
        # ни backup API, ни проверка не должны трогать шару.
        with tempfile.TemporaryDirectory(dir=db_path.parent, prefix=".backup-") as workdir:
            staged = Path(workdir) / target.name
            source = connect(db_path)
            try:
                copy = sqlite3.connect(staged)
                try:
                    source.backup(copy)
                finally:
                    copy.close()
            finally:
                source.close()

            verify_backup(staged)
            # Готовый файл уходит на место одним последовательным копированием.
            shutil.copyfile(staged, partial)

        partial.replace(target)
    finally:
        # Недописанный файл убирает за собой сам вызов: имя у него своё, и
        # следующая копия его уже не перезапишет, а уборка по сроку не видит.
        # После удачного переноса файла нет — тогда это ничего не делает.
        partial.unlink(missing_ok=True)
    _prune(dest_dir, keep_days, stamp)
    return target


def _main() -> None:
    """python -m app.backup [--keep-days N] [--dest КАТАЛОГ]

    Каталог по умолчанию — `TEACHER_BACKUP_DIR` (на шаре), потому что копия
    рядом с оригиналом не переживает потерю диска ВМ.

    Разбор — argparse, а не поиск по argv: `--dest` последним словом давал
    IndexError вместо внятного сообщения.
    """
    import argparse

    from app.clock import now
    from app.config import get_settings

    parser = argparse.ArgumentParser(prog="python -m app.backup", description="копия базы")
    parser.add_argument("--dest", type=Path, metavar="КАТАЛОГ")
    parser.add_argument(
        "--keep-days", type=int, default=DEFAULT_KEEP_DAYS, metavar="N",
        help="сколько суток хранить копии (0 — без удаления по сроку)",
    )
    args = parser.parse_args()
    if args.keep_days < 0:
        parser.error("--keep-days должен быть неотрицательным")

    # Настройки читаются после разбора: `--help` не должен требовать .env.
    settings = get_settings()
    stamp = now()
    dest = args.dest or settings.backup_dir
    path = backup_database(settings.db_path, dest, stamp, keep_days=args.keep_days)
    # Страховочные копии перед миграциями лежат НЕ здесь, а на локальном диске
    # рядом с базой (`migrate(..., backup_dir=...)` в `create_app`). Уборка
    # ходила только по каталогу назначения, и одинаковый префикс два каталога
    # не объединяет: при отсутствии новых миграций локальные копии лежали
    # месяцами, вопреки обещанным родителю двум неделям, и их возраст не был
    # виден даже на экране «Система».
    local = settings.db_path.parent / "backups"
    if local.exists() and local.resolve() != dest.resolve():
        for stale in _prune(local, args.keep_days, stamp):
            print(f"убрана локальная копия перед миграцией: {stale.name}")
    # Копия уже проверена внутри — на локальном диске. Открывать её здесь ещё
    # раз нельзя: каталог назначения на CIFS, и SQLite оставил бы там пару
    # `-wal`/`-shm` рядом с копией (замечено на живой шаре 2026-08-20).
    print(f"копия готова: {path} ({path.stat().st_size // 1024} КБ)")


if __name__ == "__main__":
    _main()
