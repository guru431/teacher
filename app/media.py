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
    from app.deletion import drain_pending, pending_erasures
    from app.vision.store import compact, purge_media

    if "--purge" not in sys.argv:
        raise SystemExit("использование: python -m app.media --purge")

    moment = now()
    conn = connect(get_settings().db_path)
    try:
        purged = purge_media(conn, today(), moment, erase=False)
        # У таймера 600 секунд на копию и уборку вместе. Очередь может быть
        # длиннее одной пачки, даже если сегодня не истёк срок ни у одного фото.
        erased = drain_pending(conn, moment, budget=180)
        left = pending_erasures(conn)
        compact(conn)
    except sqlite3.OperationalError as error:
        detail = str(error)
        if detail.startswith(("no such table:", "no such column:")):
            raise SystemExit(f"схема не готова, уборка пропущена: {detail}") from None
        raise SystemExit(f"не удалось завершить уборку: {detail}") from None
    finally:
        conn.close()
    print(f"удалено снимков по сроку хранения: {purged}")
    print(f"дочищено файлов из очереди: {erased}, осталось: {left}")


if __name__ == "__main__":
    _main()
