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
import subprocess
import sys
import tempfile
from pathlib import Path

from app.errors import Invalid, NotFound
from app.llm import LLMUnavailable, ask

# Ширина страницы в пикселях. Меньше — модель теряет мелкие цифры в заданиях,
# больше — растёт время без выигрыша в качестве.
RENDER_WIDTH = 1600
RENDER_DPI = 150
READ_PAGE = (
    "Перепиши весь текст с этой страницы учебника дословно, сохраняя номера"
    " параграфов и заданий. Формулы записывай словами или как есть. Только"
    " текст страницы, без пояснений и без своих комментариев."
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
            max_tokens=1200,
        )
    except LLMUnavailable:
        # Одна не прочитанная страница не должна ронять весь учебник: текст
        # соседних глав всё равно полезен.
        return None
    return reply.text.strip()


def total_pages(pdf: Path) -> int:
    """Число страниц в файле. Отдельной функцией — её подменяют тесты."""
    from pypdf import PdfReader

    return len(PdfReader(str(pdf)).pages)


def _store_page(conn, textbook_id: int, number: int, text: str, moment: str) -> None:
    """Страница ложится в базу сразу — своим коммитом.

    Ради этого и заведена `book_page`: прежде страницы копились в памяти и
    сохранялись в самом конце, поэтому ctrl-c, обрыв сети или перезагрузка
    теряли всю работу целиком.
    """
    conn.execute(
        "INSERT OR REPLACE INTO book_page (textbook_id, number, text, read_at)"
        " VALUES (?, ?, ?, ?)",
        (textbook_id, number, text, moment),
    )
    conn.commit()


def _read_pages(conn, textbook_id: int) -> dict[int, str]:
    return {
        row["number"]: (row["text"] or "")
        for row in conn.execute(
            "SELECT number, text FROM book_page WHERE textbook_id = ? ORDER BY number",
            (textbook_id,),
        )
    }


def recognise(
    conn, textbook_id: int, *, first: int | None = None, last: int | None = None
) -> int:
    """Распознать книгу и разложить по главам. Возвращает число глав.

    `first=None` — продолжить с первой непрочитанной страницы: прерванный
    прогон больше не начинается сначала. Явный `--from-page` перекрывает это,
    когда кусок надо перечитать заново.
    """
    from app.clock import now
    from app.textbooks.pdf import split_into_chapters
    from app.textbooks.store import _store_pieces

    book = conn.execute(
        "SELECT title, file_path FROM textbook WHERE id = ?", (textbook_id,)
    ).fetchone()
    if book is None:
        raise NotFound("Такого учебника нет.")
    if not book["file_path"]:
        raise Invalid("К учебнику не приложен файл.")

    pdf = Path(book["file_path"])
    # Файл лежит на шаре и с момента загрузки мог пропасть или испортиться:
    # разборщик ронял своё исключение, и команда отвечала трассировкой вместо
    # причины. Перевод тот же, что в `verify_pdf`.
    try:
        total = total_pages(pdf)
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
    known = _read_pages(conn, textbook_id)
    start = (
        first
        if first is not None
        else next(
            (number for number in range(1, last + 1) if number not in known), last + 1
        )
    )
    print(f"«{book['title']}»: страниц {total}, читаю с {start} по {last}")

    conn.execute(
        "UPDATE textbook SET parse_status = 'pending', page_count = ? WHERE id = ?",
        (total, textbook_id),
    )
    conn.commit()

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
            for number in range(start, last + 1):
                image = render_page(pdf, number, workdir)
                text = read_page(conn, image)
                image.unlink(missing_ok=True)
                if text is None:
                    # Модель не ответила: строки нет вовсе, и страница попадёт
                    # в следующий прогон. Пустая строка — другое: «страница
                    # прочитана, текста на ней нет».
                    continue
                _store_page(conn, textbook_id, number, text, now().isoformat())
                if number % 10 == 0 or number == last:
                    print(f"  страница {number}/{last}", flush=True)
    except BaseException:
        read = len(_read_pages(conn, textbook_id))
        # Причина пишется кодом: прерванное распознавание и скан без текста —
        # разные беды, а экран обе подписывал одинаково. Прочитанные до обрыва
        # страницы при этом остаются и видны в `pages_read`.
        conn.execute(
            "UPDATE textbook SET parse_status = 'failed', parse_error = 'interrupted',"
            " pages_read = ? WHERE id = ?",
            (read, textbook_id),
        )
        conn.commit()
        raise

    # Ноль прочитанных страниц — это отказ, а не готовая книга. Прежде
    # `read_page` превращал недоступную модель в пустую строку, `recognise`
    # успешных страниц не считал и ставил `done` безусловно: полностью
    # провалившееся распознавание заводило пустую главу «Весь учебник» и
    # объявляло учебник разобранным.
    known = _read_pages(conn, textbook_id)
    if not known:
        conn.execute(
            "UPDATE textbook SET parse_status = 'failed', parse_error = 'model',"
            " pages_read = 0 WHERE id = ?",
            (textbook_id,),
        )
        conn.commit()
        raise Invalid(
            "Ни одной страницы распознать не удалось — проверьте, отвечает ли"
            " роль vision шлюза, и повторите."
        )

    # Главы собираются из таблицы, а не из памяти: значит сборку можно
    # повторить, ничего не распознавая заново.
    pages = [known.get(number, "") for number in range(1, total + 1)]
    pieces = split_into_chapters(pages, require_text_layer=False)
    read = len(known)
    # Частичный результат называется частичным: прочитан диапазон, а не книга.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _store_pieces(conn, textbook_id, pieces)
        conn.execute(
            "UPDATE textbook SET parse_status = ?, parse_error = NULL, pages_read = ?"
            " WHERE id = ?",
            ("done" if read == total else "partial", read, textbook_id),
        )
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
    # Без `--from-page` распознавание продолжается с первой непрочитанной
    # страницы, а не начинается сначала.
    parser.add_argument("--from-page", type=int, default=None, metavar="N")
    parser.add_argument("--to-page", type=int, default=None, metavar="N")
    args = parser.parse_args()

    conn = connect(get_settings().db_path)
    try:
        chapters = recognise(
            conn, args.textbook, first=args.from_page, last=args.to_page
        )
    except (Invalid, NotFound) as error:
        raise SystemExit(str(error)) from None
    finally:
        conn.close()
    print(f"готово: глав {chapters}")


if __name__ == "__main__":
    sys.exit(_main())
