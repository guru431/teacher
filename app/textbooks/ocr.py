"""Распознавание сканированного учебника: `python -m app.textbooks.ocr --textbook N`.

Большинство школьных учебников в сети — сканы: текстового слоя в них нет
вовсе, и обычный разбор честно отвечает «это скан». Здесь страницы
рендерятся в картинки и читаются той же локальной моделью, что читает
фотографию задачи, — ничего не уходит наружу.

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


def recognise(conn, textbook_id: int, *, first: int = 1, last: int | None = None) -> int:
    """Распознать учебник и разложить по главам. Возвращает число глав."""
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
    from pypdf import PdfReader

    total = len(PdfReader(str(pdf)).pages)
    last = min(last or total, total)
    print(f"«{book['title']}»: страниц {total}, читаю с {first} по {last}")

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
    pages: list[str] = [""] * (first - 1)
    read = 0
    try:
        with tempfile.TemporaryDirectory(prefix="ocr-") as tmp:
            workdir = Path(tmp)
            for number in range(first, last + 1):
                image = render_page(pdf, number, workdir)
                text = read_page(conn, image)
                image.unlink(missing_ok=True)
                if text is not None:
                    read += 1
                pages.append(text or "")
                if number % 10 == 0 or number == last:
                    print(f"  страница {number}/{last}", flush=True)

        pieces = split_into_chapters(pages, require_text_layer=False)
    except BaseException:
        conn.execute(
            "UPDATE textbook SET parse_status = 'failed', pages_read = ? WHERE id = ?",
            (read, textbook_id),
        )
        conn.commit()
        raise

    # Ноль прочитанных страниц — это отказ, а не готовая книга. Прежде
    # `read_page` превращал недоступную модель в пустую строку, `recognise`
    # успешных страниц не считал и ставил `done` безусловно: полностью
    # провалившееся распознавание заводило пустую главу «Весь учебник» и
    # объявляло учебник разобранным.
    if not read:
        conn.execute(
            "UPDATE textbook SET parse_status = 'failed', pages_read = 0 WHERE id = ?",
            (textbook_id,),
        )
        conn.commit()
        raise Invalid(
            "Ни одной страницы распознать не удалось — проверьте, отвечает ли"
            " модель на storage-host, и повторите."
        )

    _store_pieces(conn, textbook_id, pieces)
    # Частичный результат называется частичным: прочитан диапазон, а не книга.
    whole = read == total
    conn.execute(
        "UPDATE textbook SET parse_status = ?, pages_read = ? WHERE id = ?",
        ("done" if whole else "partial", read, textbook_id),
    )
    conn.commit()
    print(f"страниц прочитано: {read} из {total}")
    return len(pieces)


def _main() -> None:
    from app.config import get_settings
    from app.db import connect

    parser = argparse.ArgumentParser(
        prog="python -m app.textbooks.ocr",
        description="распознать сканированный учебник локальной моделью",
    )
    parser.add_argument("--textbook", type=int, required=True, metavar="N")
    parser.add_argument("--from-page", type=int, default=1, metavar="N")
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
