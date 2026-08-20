import sqlite3
from pathlib import Path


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
    return conn


def migrate(conn: sqlite3.Connection, migrations_dir: Path) -> list[str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    applied = {row["name"] for row in conn.execute("SELECT name FROM schema_migrations")}

    fresh: list[str] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        if path.name in applied:
            continue
        conn.executescript(path.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_migrations (name) VALUES (?)", (path.name,))
        conn.commit()
        fresh.append(path.name)
    return fresh
