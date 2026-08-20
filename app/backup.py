"""Резервные копии базы. Единственная копия семейных данных живёт на диске ВМ.

Копируется не файлом: `cp teacher.db` при включённом WAL и одновременной
записи даёт копию, которая открывается, но содержит половину транзакции.
`sqlite3.Connection.backup()` — штатный online-backup: он согласован даже под
нагрузкой и не останавливает сервис.

Копия сначала пишется как `.part`, потом проверяется и только затем получает
итоговое имя: недописанный файл никогда не выглядит как готовая копия.
"""

import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from app.db import connect

PREFIX = "teacher-"
SUFFIX = ".db"
DEFAULT_KEEP = 14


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


def _prune(dest_dir: Path, keep: int) -> list[Path]:
    """Удалить старые копии. Имена содержат дату, поэтому сортировка = хронология."""
    copies = sorted(dest_dir.glob(f"{PREFIX}*{SUFFIX}"))
    removed = copies[:-keep] if keep and len(copies) > keep else []
    for path in removed:
        path.unlink()
    return removed


def backup_database(
    db_path: Path,
    dest_dir: Path,
    stamp: datetime,
    *,
    keep: int = DEFAULT_KEEP,
    name: str | None = None,
) -> Path:
    """Сделать проверенную копию и вернуть путь к ней."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / (name or f"{PREFIX}{stamp.strftime('%Y%m%d-%H%M%S')}{SUFFIX}")
    partial = target.with_name(target.name + ".part")
    partial.unlink(missing_ok=True)

    source = connect(db_path)
    try:
        copy = sqlite3.connect(partial)
        try:
            source.backup(copy)
        finally:
            copy.close()
    finally:
        source.close()

    verify_backup(partial)
    partial.replace(target)
    if name is None:
        _prune(dest_dir, keep)
    return target


def _main() -> None:
    """python -m app.backup [--keep N] [--dest КАТАЛОГ]

    Каталог по умолчанию — `TEACHER_BACKUP_DIR` (на шаре), потому что копия
    рядом с оригиналом не переживает потерю диска ВМ.
    """
    from app.clock import now
    from app.config import get_settings

    argv = sys.argv[1:]
    settings = get_settings()
    dest = Path(argv[argv.index("--dest") + 1]) if "--dest" in argv else settings.backup_dir
    keep = int(argv[argv.index("--keep") + 1]) if "--keep" in argv else DEFAULT_KEEP

    path = backup_database(settings.db_path, dest, now(), keep=keep)
    print(f"копия готова: {path} ({verify_backup(path)} миграций)")


if __name__ == "__main__":
    _main()
