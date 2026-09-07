"""Где взять файл книги, которого нет дома.

Общий веб-поиск для этого не годится, и это замерено, а не предположено
(2026-09-07): SearXNG на msk отвечает мусором — один движок и поиск фактически
по первому слову, на «рабочая тетрадь математика 5 класс Виленкин» он вернул
статьи про рабочую группу Windows. Профильный каталог тем же запросом первой
строкой отдаёт нужную тетрадь, поэтому источник здесь один и он предметный.

Источник объявлен интерфейсом (`search` → список кандидатов), чтобы второй
адаптер добавлялся, не трогая остальное. Второго сейчас нет намеренно:
источник, который никого не ищет, — это код без пользы, который всё равно
устареет к тому дню, когда понадобится.
"""

import html
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from app.errors import Invalid

log = logging.getLogger("teacher.books")

CATALOGUE = "https://11klasov.net/index.php"
# Каталог отвечает медленно, но не бесконечно; родитель ждёт этот запрос,
# глядя на пустой экран, поэтому пятнадцати секунд достаточно.
SEARCH_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 60
# Без User-Agent каталог отвечает отказом.
AGENT = "Mozilla/5.0 (compatible; teacher/1.0)"
MAX_CANDIDATES = 10

# Страница книги в каталоге: числовой идентификатор и .html. Служебные адреса
# (index.php?do=…) и разделы (/5-klass/) под шаблон не попадают.
_ENTRY = re.compile(r'href="(https://11klasov\.net/\d+-[^"]+\.html)"[^>]*>\s*([^<]{5,200})')
_FILE = re.compile(r'href="(https?://[^"\s]+\.pdf)"', re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    title: str
    url: str


def build_queries(
    title: str, authors: str | None = None, grade: int | None = None, kind: str = "textbook"
) -> list[str]:
    """Запросы к каталогу от точного к общему.

    Каталог ищет по всем словам разом, а не по любому из них, поэтому лишнее
    слово превращает выдачу в пустую. Замерено на живом 2026-09-07:
    «рабочая тетрадь Математика 5 класс» находит нужную книгу, а тот же запрос
    с автором — ничего, потому что на странице тетради фамилия стоит в
    родительном падеже («Виленкина» против введённого «Виленкин»). Отсюда
    лесенка: сначала с автором, потом без него.

    Слова «рабочая тетрадь» добавляются, только если их нет в названии: иначе
    запрос повторяет сам себя и снова сужается до нуля.
    """
    head = "рабочая тетрадь " if kind == "workbook" and "тетрад" not in title.lower() else ""
    base = f"{head}{title.strip()}"
    if grade and "класс" not in title.lower():
        base = f"{base} {grade} класс"

    # Автор — одной фамилией: инициалы пишут то «Н.Я.», то «Н. Я.», и лишняя
    # точка так же обнуляет выдачу.
    surname = authors.strip().split()[0] if authors and authors.strip() else ""
    ladder = [f"{base} {surname}" if surname else base, base]
    return list(dict.fromkeys(query for query in ladder if query))


def parse_catalogue(page: str) -> list[Candidate]:
    """Кандидаты из выдачи каталога, по одному на ссылку."""
    found: dict[str, Candidate] = {}
    for url, title in _ENTRY.findall(page):
        clean = " ".join(html.unescape(title).split())
        if not clean or url in found:
            continue
        found[url] = Candidate(title=clean, url=url)
    return list(found.values())[:MAX_CANDIDATES]


def direct_files(page: str) -> list[str]:
    """Прямые ссылки на PDF со страницы. Пусто — файл за регистрацией."""
    seen: list[str] = []
    for url in _FILE.findall(page):
        if url not in seen:
            seen.append(url)
    return seen


def _fetch_text(url: str, data: bytes | None = None) -> str:
    request = urllib.request.Request(url, data=data, headers={"User-Agent": AGENT})
    try:
        with urllib.request.urlopen(request, timeout=SEARCH_TIMEOUT) as answer:
            # Кодировку каталог объявляет не всегда; «сломанные» байты заменяются,
            # а не роняют поиск целиком.
            return answer.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        log.warning("каталог не ответил (%s)", type(error).__name__)
        raise Invalid(
            "Каталог учебников сейчас не отвечает. Попробуйте позже или"
            " приложите файл сами."
        ) from error


def search(query: str) -> list[Candidate]:
    """Найти книгу в каталоге. Сетевой вызов."""
    form = urllib.parse.urlencode(
        {"do": "search", "subaction": "search", "story": query}
    ).encode()
    return parse_catalogue(_fetch_text(CATALOGUE, data=form))


def find(
    title: str, authors: str | None = None, grade: int | None = None, kind: str = "textbook"
) -> list[Candidate]:
    """Найти книгу, спускаясь по лесенке запросов до первой непустой выдачи.

    Второй запрос уходит только тогда, когда первый ничего не нашёл: у
    точного запроса выдача короткая и верная, и разбавлять её общей незачем.
    """
    for query in build_queries(title, authors, grade, kind):
        found = search(query)
        if found:
            return found
    return []


def direct_file_on(page_url: str) -> str | None:
    """Прямая ссылка на PDF на странице кандидата, если она там есть."""
    files = direct_files(_fetch_text(page_url))
    return files[0] if files else None
