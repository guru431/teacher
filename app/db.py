import logging
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: соединение живёт один запрос и никуда не
    # расшаривается, а FastAPI исполняет синхронную зависимость и синхронный
    # роут разными вызовами anyio.to_thread.run_sync — то есть в разных потоках
    # пула. С проверкой по умолчанию первое же одновременное обращение двух
    # устройств даёт ProgrammingError, причём одиночные тесты этого не ловят.
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    # docs/data-lifecycle.md обещает родителю, что удаление действительно удаляет
    # строки, а не помечает их. По умолчанию SQLite оставляет содержимое в
    # освободившихся страницах файла: удалённое имя ребёнка или реплика диалога
    # читались бы с диска до ближайшего VACUUM. На базе такого размера
    # перезапись страниц ничего не стоит, а обещание становится правдой.
    conn.execute("PRAGMA secure_delete = ON")
    return conn


def checkpoint_deleted_data(conn: sqlite3.Connection) -> None:
    """По возможности обрезать WAL после удаления, не задерживая запрос."""
    timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        conn.execute("PRAGMA busy_timeout = 0")
        busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            log.info("активное соединение отложило очистку WAL до следующей попытки")
    except sqlite3.OperationalError:
        log.warning("не удалось очистить WAL после удаления", exc_info=True)
    finally:
        conn.execute(f"PRAGMA busy_timeout = {timeout}")


def migrate(
    conn: sqlite3.Connection,
    migrations_dir: Path,
    *,
    backup_dir: Path | None = None,
    backup_max_copies: int | None = None,
) -> list[str]:
    """Применить неприменённые миграции. Каждая — целиком или никак.

    `executescript()` сам по себе фиксирует каждый оператор: миграция из пяти
    операторов, упавшая на третьем, оставляла схему в состоянии, которого нет
    ни в одной версии кода. Поэтому скрипт исполняется внутри явной
    транзакции вместе с записью в `schema_migrations` — «применено» и
    «применилось» перестают расходиться.

    `backup_dir` — куда положить копию базы перед первой же применяемой
    миграцией. Копию делают, если база уже прошла хотя бы одну миграцию.
    """
    # Миграции, приводящие данные к виду, который задаёт код, зовут ту же
    # функцию, что и код. Своими силами SQLite этого не может: `lower()` знает
    # только латиницу — ровно та причина, по которой понадобилась 004.
    from app.validation import normalise_login

    conn.create_function("normalise_login", 1, normalise_login, deterministic=True)

    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.commit()
    applied = {row["name"] for row in conn.execute("SELECT name FROM schema_migrations")}
    pending = [path for path in sorted(migrations_dir.glob("*.sql")) if path.name not in applied]
    if not pending:
        return []

    if backup_dir is not None and applied:
        from app.backup import backup_database, prune_migration_backups
        from app.clock import now

        backup_database(
            Path(conn.execute("PRAGMA database_list").fetchone()["file"]),
            backup_dir,
            now(),
            max_copies=backup_max_copies,
            label=f"before-{pending[0].stem}",
            migration_attempt=True,
        )

    fresh: list[str] = []
    for path in pending:
        record = path.name.replace("'", "''")
        script = (
            "BEGIN;\n"
            f"{path.read_text(encoding='utf-8')}\n"
            f"INSERT INTO schema_migrations (name) VALUES ('{record}');\n"
            "COMMIT;"
        )
        try:
            conn.executescript(script)
        except sqlite3.Error:
            conn.rollback()
            raise
        fresh.append(path.name)
    if backup_dir is not None and applied:
        prune_migration_backups(backup_dir, now(), backup_max_copies)
    return fresh
