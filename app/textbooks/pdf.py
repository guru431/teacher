"""Разбор PDF учебника: страницы → текст → главы.

Работает с текстовым слоем, а не с картинками: у школьных PDF он обычно есть,
и постраничный vision в облаке — самая дорогая операция проекта (раздел 12
спецификации), её нельзя делать по умолчанию. Если текстового слоя нет, файл
честно объявляется сканом, а не молча заводит пустые главы.

Заголовки ищутся по нумерации из оглавления школьных учебников: «§ 12.»,
«Глава III», «24. Объёмы». Модель для этого не нужна и обошлась бы дороже
без выигрыша в качестве.

Качество разбиения числом кусков не измеряется: шаблон принимает и строку
упражнения вида «14. Реши задачу», поэтому «115 глав» на трёхсотстраничной
книге говорит только о числе срабатываний. Проверять границы надо выборкой
реальных заголовков.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pypdf import PasswordType, PdfReader
from pypdf.errors import DependencyError, FileNotDecryptedError

# «§ 3», «Глава II», «§3.» и голая нумерация пункта в начале строки: «14. Деление
# с остатком». Последняя форма самая частая и самая опасная — она же совпадает с
# номером задачи, поэтому требуется пробел и заглавная буква после точки.
#
# Без `re.IGNORECASE`, и это принципиально: под ним `[А-ЯЁ]` совпадало и со
# строчной буквой, из-за чего строка задания «14. реши задачу» распознавалась
# как заголовок главы. Со страницы берётся один заголовок — первый, — и такое
# совпадение съедало настоящий заголовок. Слова, которые школьные учебники
# печатают то прописными, то с заглавной, перечислены явно.
_HEADING = re.compile(
    r"^\s*(?:"
    # Номер после § необязателен: в живом учебнике Мединского (2026) он
    # нарисован графикой, и в тексте страницы остаётся «§ Древнейшие люди».
    # Шаблон с обязательной цифрой не находил в нём ни одного параграфа.
    r"(?P<para>§\s*\d*[.\s]?)"
    r"|(?P<glava>(?:ГЛАВА|Глава|глава)\s+[IVXLC\d]+)"
    r"|(?P<item>\d{1,3}\.\s+(?=[А-ЯЁ]))"
    r")\s*(?P<title>.{0,120})",
    re.MULTILINE,
)
MIN_TEXT_PER_PAGE = 60


class NoTextLayer(RuntimeError):
    """PDF без текстового слоя: скан. Разбирать нечем, нужен vision."""


class NotAPdf(RuntimeError):
    """Файл не открывается как PDF: битый, обрезанный или вовсе не он."""


# Подменённый архив на гигабайт учебником не бывает, а вот маленький PDF бывает
# (одна страница правил). Нижней границы здесь нет намеренно: она есть у
# скачивания по ссылке, где файл выбирал не человек.
MAX_PDF_BYTES = 200 * 1024 * 1024


@contextmanager
def open_pdf(path: Path) -> Iterator[PdfReader]:
    """Читайте PDF с диска; для изданий без пароля открытия допустим пустой пароль."""
    try:
        with path.open("rb") as file:
            if file.read(5) != b"%PDF-":
                raise NotAPdf("файл не открывается как PDF")
            file.seek(0)
            reader = PdfReader(file)
            if reader.is_encrypted and reader.decrypt("") != PasswordType.USER_PASSWORD:
                raise FileNotDecryptedError("требуется пароль открытия")
            yield reader
    except FileNotDecryptedError as error:
        raise NotAPdf("файл защищён паролем") from error
    except DependencyError as error:
        raise NotAPdf("шифрование PDF не поддерживается") from error
    except OSError as error:
        raise NotAPdf("файл не читается") from error
    except NotAPdf:
        raise
    except Exception as error:
        raise NotAPdf(f"файл повреждён ({type(error).__name__})") from error


def verify_pdf(path: Path) -> int:
    """Проверить файл до того, как он заменит прежний. Возвращает число страниц.

    Раньше ручная загрузка смотрела только на расширение: `bad.pdf` с любым
    содержимым менял путь книги, стирал прежний файл и падал внутри разборщика
    (`PdfStreamError` → 500). Книга оставалась и без старого файла, и с мусором
    вместо нового, в статусе `pending` навсегда.

    Подпись `%PDF` сама по себе тоже ничего не доказывает — её видно в первых
    байтах любого файла, начинающегося с этих знаков, — поэтому файл ещё и
    открывается разборщиком и у него считаются страницы. Скан при этом
    проходит: отсутствие текстового слоя — вопрос разбора, а не исправности.
    """
    try:
        size = path.stat().st_size
    except OSError as error:
        raise NotAPdf("файл не читается") from error
    if size > MAX_PDF_BYTES:
        raise NotAPdf("файл больше 200 МБ — это не школьный учебник")
    with open_pdf(path) as reader:
        pages = len(reader.pages)
    if not pages:
        raise NotAPdf("в файле нет ни одной страницы")
    return pages


@dataclass(frozen=True)
class Piece:
    number: str | None
    title: str
    text: str
    page_from: int
    page_to: int


def read_pages(path: Path) -> list[str]:
    """Текст постранично. Пустые страницы остаются пустыми строками —
    нумерация страниц должна совпадать с бумажной книгой."""
    with open_pdf(path) as reader:
        return [(page.extract_text() or "").strip() for page in reader.pages]


def has_text_layer(pages: list[str]) -> bool:
    """Хотя бы часть страниц с настоящим текстом, а не с подписями к картинкам.

    Порог не может превышать длину документа. Прежде он требовал минимум трёх
    заполненных страниц от файла любого размера, и лист правил на одну-две
    страницы — тот самый, который `verify_pdf` прямо разрешает, — объявлялся
    сканом: `parse_file` предлагал распознавание файлу, текст в котором есть.
    """
    filled = [page for page in pages if len(page) >= MIN_TEXT_PER_PAGE]
    return bool(pages) and len(filled) >= min(max(3, len(pages) // 10), len(pages))


def split_into_chapters(
    pages: list[str], *, require_text_layer: bool = True
) -> list[Piece]:
    """Разбить книгу на главы по заголовкам.

    Если заголовков не нашлось вовсе, книга не выбрасывается: она кладётся
    одним куском. Учебник без структуры всё равно полезен для поиска, а
    пустая полка бесполезна совсем.

    `require_text_layer=False` — для страниц, уже распознанных моделью: там
    текст взялся не из файла, и проверять исходный слой не только незачем, но
    и неверно — она отвергла бы как раз то, ради чего распознавание делалось.
    """
    if require_text_layer and not has_text_layer(pages):
        raise NoTextLayer("в файле нет текстового слоя — это скан")

    marks: list[tuple[int, str | None, str]] = []
    for index, page in enumerate(pages):
        for match in _HEADING.finditer(page):
            number = (match.group("para") or match.group("glava") or match.group("item") or "").strip()
            title = match.group("title").strip().split("\n")[0]
            if not title or len(title) < 3:
                continue
            marks.append((index, number.rstrip(". ") or None, title))
            break  # один заголовок со страницы: внутри главы нумерация задач мешает

    if not marks:
        whole = "\n".join(pages).strip()
        return [Piece(None, "Весь учебник", whole, 1, len(pages))]

    pieces: list[Piece] = []
    for position, (page_index, number, title) in enumerate(marks):
        end = marks[position + 1][0] if position + 1 < len(marks) else len(pages)
        text = "\n".join(pages[page_index:end]).strip()
        pieces.append(
            Piece(
                number=number,
                title=title,
                text=text,
                page_from=page_index + 1,
                page_to=end,
            )
        )
    return pieces
