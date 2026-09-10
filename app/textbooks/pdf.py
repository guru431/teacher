"""Разбор PDF учебника: страницы → текст → главы.

Работает с текстовым слоем, а не с картинками: у школьных PDF он обычно есть,
и постраничный vision в облаке — самая дорогая операция проекта (раздел 12
спецификации), её нельзя делать по умолчанию. Если текстового слоя нет, файл
честно объявляется сканом, а не молча заводит пустые главы.

Заголовки ищутся по нумерации из оглавления школьных учебников: «§ 12.»,
«Глава III», «24. Объёмы». Модель для этого не нужна и обошлась бы дороже
без выигрыша в качестве.
"""

import re
from dataclasses import dataclass
from pathlib import Path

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
    try:
        from pypdf import PdfReader
    except ImportError as error:  # pragma: no cover — зависимость в pyproject
        raise NoTextLayer("не установлен pypdf") from error

    reader = PdfReader(str(path))
    return [(page.extract_text() or "").strip() for page in reader.pages]


def has_text_layer(pages: list[str]) -> bool:
    """Хотя бы часть страниц с настоящим текстом, а не с подписями к картинкам."""
    filled = [page for page in pages if len(page) >= MIN_TEXT_PER_PAGE]
    return len(filled) >= max(3, len(pages) // 10)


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
