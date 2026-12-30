"""Распознавание сканированного учебника: `python -m app.textbooks.ocr --textbook N`.

Большинство школьных учебников в сети — сканы: текстового слоя в них нет
вовсе, и обычный разбор честно отвечает «это скан». Здесь страницы
рендерятся в картинки и читаются облачной ролью `vision` шлюза: изданная
книга данных ребёнка не содержит. Фотографию задачи читает другая, локальная
роль — см. `ROLES` в app/llm.py.

Отдельной командой, а не кнопкой в форме: страница распознаётся ~13 секунд,
учебник на 170 страниц — почти сорок минут. Столько браузер не ждёт, а
Apache обрывает запрос по `timeout=300`. Родитель запускает это один раз на
учебник, дальше текст лежит в главах.

Порядок распознавания важен: сначала все страницы, потом разбор на главы тем
же `split_into_chapters`, что и для обычного PDF, — заголовки в
распознанном тексте те же самые, и второй разборщик заводить незачем.
"""

import argparse
import base64
import logging
import math
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from app.deletion import record_identity
from app.errors import Conflict, Invalid, NotFound
from app.clock import now, today as local_today
from app.llm import DAILY_LIMIT_USD, PRICES, LLMStop, LLMUnavailable, ask, budget_status, spent_today
from app.textbooks.pdf import verify_pdf
from app.textbooks.store import (
    _mark_failed,
    _mark_failed_in_transaction,
    _store_pieces,
    require_file_version,
)

log = logging.getLogger("teacher.textbooks.ocr")

# Ширина страницы в пикселях. Меньше — модель теряет мелкие цифры в заданиях,
# больше — растёт время без выигрыша в качестве.
RENDER_WIDTH = 1600
RENDER_DPI = 150
BLANK_PAGE = "[[ПУСТАЯ_СТРАНИЦА]]"
MAX_CONSECUTIVE_FAILURES = 5
CHAT_RESERVE_USD = 0.30
PAGE_OUTPUT_TOKENS = 1200
# Резерв до вызова для страницы с длинной стороной не более 1600 пикселей.
PAGE_INPUT_TOKEN_ESTIMATE = 8192
READ_PAGE = (
    "Перепиши весь текст с этой страницы учебника дословно, сохраняя номера"
    " параграфов и заданий. Формулы записывай словами или как есть. Только"
    " текст страницы, без пояснений и без своих комментариев."
    f" Если на странице совсем нет текста, выведи только {BLANK_PAGE}."
)


def render_page(pdf: Path, number: int, workdir: Path) -> Path:
    """Одна страница PDF → JPEG. Рендерит `pdftoppm` из poppler.

    Через внешнюю утилиту, а не библиотекой: poppler уже стоит на хосте, а
    ещё одна зависимость ради рендера в проекте, где всего пять пакетов, —
    лишняя.
    """
    prefix = workdir / f"p{number}"
    subprocess.run(
        [
            "pdftoppm", "-f", str(number), "-l", str(number),
            "-r", str(RENDER_DPI), "-jpeg", "-scale-to", str(RENDER_WIDTH),
            str(pdf), str(prefix),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    made = sorted(workdir.glob(f"p{number}-*.jpg"))
    if not made:
        raise Invalid(f"Не удалось отрисовать страницу {number}.")
    return made[0]


def read_page(conn, image: Path) -> str | None:
    """Текст страницы. `None` — модель не ответила (это НЕ пустая страница).

    Разница существенная: пустая строка означала и «на странице нет текста», и
    «Ollama лежит», поэтому полностью провалившееся распознавание выглядело как
    книга из пустых страниц — и объявлялось готовым.
    """
    encoded = base64.b64encode(image.read_bytes()).decode()
    try:
        reply = ask(
            conn,
            "vision",
            [{"role": "user", "content": READ_PAGE}],
            images=[encoded],
            temperature=0.1,
            max_tokens=PAGE_OUTPUT_TOKENS,
        )
    except LLMStop:
        raise
    except LLMUnavailable:
        # Одна не прочитанная страница не должна ронять весь учебник: текст
        # соседних глав всё равно полезен.
        return None
    text = reply.text.strip()
    return "" if text == BLANK_PAGE else text or None


def total_pages(pdf: Path) -> int:
    """Число страниц в файле. Отдельной функцией — её подменяют тесты."""
    return verify_pdf(pdf)


def _store_page(
    conn, textbook_id: int, number: int, text: str, moment: str, version: str, identity: str,
) -> None:
    """Страница ложится в базу сразу — своим коммитом.

    Ради этого и заведена `book_page`: прежде страницы копились в памяти и
    сохранялись в самом конце, поэтому ctrl-c, обрыв сети или перезагрузка
    теряли всю работу целиком.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        require_file_version(conn, textbook_id, version, identity)
        conn.execute(
            "INSERT OR REPLACE INTO book_page (textbook_id, number, text, read_at)"
            " VALUES (?, ?, ?, ?)",
            (textbook_id, number, text, moment),
        )
        conn.execute(
            "UPDATE textbook SET pages_read ="
            " (SELECT COUNT(*) FROM book_page WHERE textbook_id = ?) WHERE id = ?",
            (textbook_id, textbook_id),
        )


def _read_pages(conn, textbook_id: int) -> dict[int, str]:
    return {
        row["number"]: (row["text"] or "")
        for row in conn.execute(
            "SELECT number, text FROM book_page WHERE textbook_id = ? ORDER BY number",
            (textbook_id,),
        )
    }


def recognise(
    conn, textbook_id: int, *, first: int | None = None, last: int | None = None,
    max_usd: float | None = None,
) -> int:
    """Распознать книгу и разложить по главам. Возвращает число глав.

    `first=None` — пропускать все прочитанные страницы, включая пустые листы.
    Явный `--from-page` перечитывает запрошенный диапазон.
    """
    from app.textbooks.pdf import split_into_chapters
    if max_usd is not None and (not math.isfinite(max_usd) or max_usd < 0):
        raise Invalid("Лимит --max-usd должен быть конечным неотрицательным числом.")
    identity = record_identity(conn, "textbook", textbook_id)
    book = conn.execute(
        "SELECT title, file_path FROM textbook WHERE id = ?", (textbook_id,)
    ).fetchone()
    if book is None:
        raise NotFound("Такого учебника нет.")
    if not book["file_path"]:
        raise Invalid("К учебнику не приложен файл.")

    version = book["file_path"]
    pdf = Path(version)
    # Файл лежит на шаре и с момента загрузки мог пропасть или испортиться:
    # разборщик ронял своё исключение, и команда отвечала трассировкой вместо
    # причины. Перевод тот же, что в `verify_pdf`.
    try:
        total = total_pages(pdf)
    except Invalid:
        raise
    except Exception as error:
        raise Invalid(
            f"Файл учебника не читается ({type(error).__name__}) — приложите его заново."
        ) from error
    last = total if last is None else min(last, total)
    # Границы проверяются явно: `last or total` превращал `--to-page 0` в «до
    # конца книги», а нулевая или отрицательная `--from-page` уходила в
    # `pdftoppm` номером несуществующей страницы.
    if last < 1 or (first is not None and not 1 <= first <= last):
        raise Invalid(f"Страницы — от 1 до {total}, и первая не позже последней.")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        require_file_version(conn, textbook_id, version, identity)
        known = _read_pages(conn, textbook_id)
        conn.execute(
            "UPDATE textbook SET parse_status = 'pending', parse_error = NULL, page_count = ?"
            " WHERE id = ?",
            (total, textbook_id),
        )
    numbers = (
        list(range(first, last + 1)) if first is not None
        else [number for number in range(1, last + 1) if number not in known]
    )
    print(f"«{book['title']}»: страниц {total}, в очереди {len(numbers)}")
    read_now = failures = 0
    stop: str | None = None
    stop_reason: str | None = None
    start_usage = conn.execute("SELECT COALESCE(MAX(id), 0) FROM llm_usage").fetchone()[0]
    price_in, price_out = PRICES["vision"]
    next_page_estimate = (PAGE_INPUT_TOKEN_ESTIMATE * price_in + PAGE_OUTPUT_TOKENS * price_out) / 1_000_000

    # Распознавание идёт сорок минут, и оборвать его может что угодно — сеть,
    # ctrl-c, перезагрузка. Прежде статус так и оставался `pending` навсегда, и
    # родитель неделями видел «разбираем». Теперь падение переводит книгу в
    # `failed`: неудача видна сразу и её можно повторить.
    #
    # `except BaseException` ловит ctrl-c и SystemExit, но не жёсткое убийство
    # процесса и не перезагрузку: после них книга остаётся в `pending`, и это
    # брошенное задание видно по статусу — вместе с `pages_read`.
    try:
        with tempfile.TemporaryDirectory(prefix="ocr-") as tmp:
            workdir = Path(tmp)
            for number in numbers:
                require_file_version(conn, textbook_id, version, identity)
                day = local_today()
                if budget := budget_status(conn, day):
                    stop, stop_reason = "budget", budget
                    break
                if spent_today(conn, day.isoformat()) + next_page_estimate > DAILY_LIMIT_USD - CHAT_RESERVE_USD:
                    stop, stop_reason = "budget", "дневной остаток оставлен для подсказок"
                    break
                if max_usd is not None:
                    spent = conn.execute(
                        "SELECT COALESCE(SUM(cost_estimate), 0) FROM llm_usage"
                        " WHERE id > ? AND model = 'vision'", (start_usage,),
                    ).fetchone()[0]
                    if spent + next_page_estimate > max_usd:
                        stop, stop_reason = "budget", "достигнут лимит --max-usd"
                        break
                image = render_page(pdf, number, workdir)
                require_file_version(conn, textbook_id, version, identity)
                try:
                    text = read_page(conn, image)
                except LLMStop as error:
                    stop, stop_reason = "model", str(error)
                    break
                finally:
                    image.unlink(missing_ok=True)
                if text is None:
                    failures += 1
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        stop, stop_reason = "model", "модель не прочитала несколько страниц подряд"
                        break
                    continue
                failures = 0
                _store_page(conn, textbook_id, number, text, now().isoformat(), version, identity)
                read_now += 1
                if number % 10 == 0 or number == last:
                    print(f"  страница {number}/{last}", flush=True)
        # Собираем главы из последних сохранённых страниц. Для того же файла
        # другой прогон мог дописать страницы, пока этот ожидал модель.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            require_file_version(conn, textbook_id, version, identity)
            known = _read_pages(conn, textbook_id)
            read = len(known)
            if numbers and not read_now and stop is None:
                stop, stop_reason = "model", "ни одна страница из очереди не прочитана"
            if read:
                pages = [known.get(number, "") for number in range(1, total + 1)]
                pieces = split_into_chapters(pages, require_text_layer=False)
                _store_pieces(conn, textbook_id, pieces, complete=read == total)
                conn.execute(
                    "UPDATE textbook SET parse_status = ?, parse_error = ?, pages_read = ?"
                    " WHERE id = ?",
                    ("done" if read == total and stop is None else "partial", stop, read, textbook_id),
                )
            else:
                _mark_failed_in_transaction(conn, textbook_id, stop or "model")
    except (Conflict, NotFound):
        raise
    except BaseException:
        try:
            _mark_failed(conn, textbook_id, version, identity, "interrupted")
        except (Conflict, NotFound):
            pass
        except sqlite3.Error:
            log.exception("не удалось сохранить сбой распознавания книги %d", textbook_id)
        raise

    if numbers and not read_now:
        raise Invalid(
            "Ни одной страницы распознать не удалось — проверьте, отвечает ли"
            f" роль vision шлюза, и повторите. Причина: {stop_reason or 'ответ отсутствует'}."
        )

    if stop_reason:
        print(f"Распознавание остановлено: {stop_reason}.")
    print(f"страниц прочитано: {read} из {total}")
    return len(pieces)


def _main() -> None:
    from app.config import get_settings
    from app.db import connect

    parser = argparse.ArgumentParser(
        prog="python -m app.textbooks.ocr",
        description="распознать сканированный учебник моделью (роль vision шлюза)",
    )
    parser.add_argument("--textbook", type=int, required=True, metavar="N")
    # Без `--from-page` распознавание пропускает готовые страницы.
    parser.add_argument("--from-page", type=int, default=None, metavar="N")
    parser.add_argument("--to-page", type=int, default=None, metavar="N")
    parser.add_argument("--max-usd", type=float, default=None, metavar="USD",
                        help="лимит оценки стоимости прогона с резервом на очередную страницу")
    args = parser.parse_args()

    conn = connect(get_settings().db_path)
    try:
        chapters = recognise(
            conn, args.textbook, first=args.from_page, last=args.to_page, max_usd=args.max_usd,
        )
    except (Conflict, Invalid, NotFound) as error:
        raise SystemExit(str(error)) from None
    finally:
        conn.close()
    print(f"готово: глав {chapters}")


if __name__ == "__main__":
    sys.exit(_main())
