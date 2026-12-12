"""Уборка снимков по сроку хранения: `python -m app.media --purge`.

Отдельной командой, а не внутри `app.backup`: копию базы делает и выкладка —
до рестарта сервиса, когда новая миграция ещё не применена. Уборка, вызванная
оттуда, падала на «no such table: retention» и роняла выкладку целиком
(06.09.2026). Схему меняет приложение при старте, и уборка идёт после него,
ежедневным таймером.
"""

import sqlite3
import sys


def _main() -> None:
    from app.clock import now, today
    from app.config import get_settings
    from app.db import connect
    from app.deletion import erase_pending, pending_erasures
    from app.vision.store import purge_media

    if "--purge" not in sys.argv:
        raise SystemExit("использование: python -m app.media --purge")

    moment = now()
    conn = connect(get_settings().db_path)
    try:
        purged = purge_media(conn, today(), moment)
        # Файлы, которые не стёрлись вместе со своими записями (не было прав,
        # отваливалась шара). Путь лежит в очереди, и ночная уборка — как раз то
        # место, где её надо разгребать: в запросном пути ждать шару нельзя.
        erased = erase_pending(conn, moment)
        left = pending_erasures(conn, moment)
    except sqlite3.OperationalError as error:
        # Схема ещё старая: сервис не перезапускался после выкладки. Это не
        # поломка уборки — она подождёт до следующего запуска.
        raise SystemExit(f"схема не готова, уборка пропущена: {error}") from None
    finally:
        conn.close()
    print(f"удалено снимков по сроку хранения: {purged}")
    print(f"дочищено файлов из очереди: {erased}, осталось: {left}")


if __name__ == "__main__":
    _main()
