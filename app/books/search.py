"""Где взять файл книги, которого нет дома.

Источник один и он предметный — профильный каталог. Основание: замер
2026-09-07 на ОДНОМ инструменте общего поиска (SearXNG на msk, один движок) —
на «рабочая тетрадь математика 5 класс Виленкин» он вернул статьи про рабочую
группу Windows, а каталог тем же запросом первой строкой отдал нужную тетрадь.
Это довод в пользу каталога как простого решения, а не доказательство
бесполезности веб-поиска вообще: другие инструменты не проверялись, и если
каталога однажды не хватит, мерить надо заново.

Источник объявлен интерфейсом (`search` → список кандидатов), чтобы второй
адаптер добавлялся, не трогая остальное. Второго сейчас нет намеренно:
источник, который никого не ищет, — это код без пользы, который всё равно
устареет к тому дню, когда понадобится.

Успешный ответ каталога и первый кандидат в выдаче не доказывают, что это то
самое издание, — поэтому сам сервис прикладывает файл только при совпавшем
ISBN (`look_at`).
"""

import html
import http.client
import http.cookiejar
import ipaddress
import logging
import re
import socket
import sqlite3
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Iterator

from app.deletion import record_identity
from app.errors import Conflict, Invalid, NotFound

log = logging.getLogger("teacher.books")

CATALOGUE = "https://11klasov.net/index.php"
# Хосты каталога: страницы книг и зеркало файлов. Закрытый список — см.
# `from_catalogue`.
CATALOGUE_HOSTS = ("11klasov.net",)
# Каталог отвечает медленно, но не бесконечно; родитель ждёт этот запрос,
# глядя на пустой экран, поэтому пятнадцати секунд достаточно.
SEARCH_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 60
# Без User-Agent каталог отвечает отказом.
AGENT = "Mozilla/5.0 (compatible; teacher/1.0)"
MAX_CANDIDATES = 10
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_COMPANION_PARTS = 6
COMPANION_TIMEOUT = 120
# Пустышка в килобайт и подменённый архив на гигабайт одинаково не учебник.
MIN_PDF_BYTES = 100 * 1024
MAX_PDF_BYTES = 200 * 1024 * 1024

# Страница книги в каталоге: числовой идентификатор и .html. Служебные адреса
# (index.php?do=…) и разделы (/5-klass/) под шаблон не попадают.
_ENTRY = re.compile(r'href="(https://11klasov\.net/\d+-[^"]+\.html)"[^>]*>\s*([^<]{5,200})')
# Прямая ссылка на PDF или кнопка скачивания каталога. Вторая форма —
# единственная, что есть на 11klasov: проверено на живом 2026-09-15, прямых
# `.pdf` на страницах книг нет вовсе. Служебные адреса (`do=register`,
# `do=lostpassword`) под шаблон не попадают: требуется именно `do=download`.
_FILE = re.compile(
    r'href="(https?://[^"\s]+?(?:\.pdf|index\.php\?do=download&(?:amp;)?id=\d+))"',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Candidate:
    title: str
    url: str


def _fold(text: str) -> str:
    """«ё» → «е»: каталог сверяет буквы буквально.

    Замер 2026-09-15: «рабочая тетрадь Математика 5 класс Ткачёва» — ноль
    результатов, та же строка через «е» — нужная тетрадь первой строкой.
    """
    return text.replace("ё", "е").replace("Ё", "Е")


def build_queries(
    title: str,
    authors: str | None = None,
    grade: int | None = None,
    kind: str = "textbook",
    isbn: str | None = None,
) -> list[str]:
    """Запросы к каталогу от точного к общему.

    Каталог ищет по всем словам разом, а не по любому из них, поэтому лишнее
    слово превращает выдачу в пустую. Отсюда два правила, оба с живых замеров.

    Первое: фамилия автора в запрос НЕ идёт. На страницах каталога она стоит в
    родительном падеже («Виленкина» против введённого «Виленкин»), и запрос с
    ней даёт ноль. Автор не выбрасывается — он поднимает нужного кандидата в
    `rank_by_author`.

    Второе: «ё» приводится к «е», иначе «Ткачёва» не находит «Ткачеву».

    Первой ступенью идёт ISBN, если он есть: это единственный точный
    идентификатор издания. Не нашлось — спускаемся к названию.

    Слова «рабочая тетрадь» добавляются, только если их нет в названии: иначе
    запрос повторяет сам себя и снова сужается до нуля.
    """
    clean = _fold(title.strip())
    head = "рабочая тетрадь " if kind == "workbook" and "тетрад" not in clean.lower() else ""
    base = f"{head}{clean}"
    if grade and "класс" not in clean.lower():
        base = f"{base} {grade} класс"

    ladder = [(isbn or "").strip(), base]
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
    """Ссылки на файл со страницы, в порядке появления. Пусто — файла нет.

    Порядок важен: у издания в двух частях первая кнопка — первая часть, и
    родитель выбирает по этому порядку.
    """
    return list(dict.fromkeys(html.unescape(found) for found in _FILE.findall(page)))


def _fetch_text(url: str, data: bytes | None = None) -> str:
    """Страница каталога. Политика исходящих та же, что у скачивания файла.

    Используем общий opener для HTML и PDF, чтобы одинаково проверять
    адреса исходящих запросов и перенаправлений.
    """
    request = urllib.request.Request(url, data=data, headers={"User-Agent": AGENT})
    try:
        with _opener().open(request, timeout=SEARCH_TIMEOUT) as answer:
            # Кодировку каталог объявляет не всегда; «сломанные» байты заменяются,
            # а не роняют поиск целиком.
            page = answer.read(MAX_HTML_BYTES + 1)
            if len(page) > MAX_HTML_BYTES:
                raise Invalid("Страница каталога слишком большая. Приложите файл сами.")
            return page.decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException) as error:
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


def _stem(word: str) -> str:
    """Отбросить окончание слова. Каталог ищет подстроками, и это довольно.

    В заголовках тетрадей предмет стоит в косвенном падеже («рабочая тетрадь
    ПО БИОЛОГИИ»), а у нас он записан именительным («Биология»), и запрос с
    ним даёт ноль. Замер 2026-09-15 на живом: «биологи» — находит, «биология»
    и «по биологии» — первая ноль, вторая одна книга; «русск язык» — девять,
    «русский язык» — ноль. Поэтому режется окончание, а не заводится таблица
    склонений: падежей у школьного предмета больше, чем стоит их перечислять.
    """
    if len(word) < 5:
        return word
    if word[-2:] in ("ий", "ый", "ой", "ая", "яя", "ое", "ые", "ие"):
        return word[:-2]
    if word[-1] in "аяеиоуы":
        return word[:-1]
    return word


# Как называется книга-спутник в заголовках каталога. Тетрадь и сборник тестов
# подбираются к учебнику одинаково, и различаются ровно этим словом.
COMPANION_WORDS = {"workbook": "рабочая тетрадь", "tests": "тесты"}


def companion_queries(subject: str, grade: int | None, kind: str = "workbook") -> list[str]:
    """Два уклада заголовка. Каталог ищет слова В ТОМ ЖЕ ПОРЯДКЕ, что в запросе.

    Строится из названия ПРЕДМЕТА, а не учебника. Название учебника длиннее
    ровно на то, что обнуляет выдачу: «Математика. 5 класс. Часть 1» — ноль
    результатов (замер на живом 2026-09-15, все десять учебников семьи давали
    ноль). Части, редакция и авторский состав учебника к тетради не относятся
    вовсе: у неё свой автор.

    Порядок слов решает: «Ткачева математика» — ноль, «математика … Ткачева» —
    находит, то есть поиск сводится к подстановке «%» между словами запроса.
    А заголовки тетрадей написаны двумя разными укладами: старый —
    «Рабочая тетрадь ПО математике. 5 класс», новый — «Математика. 5 класс.
    Базовый уровень. Рабочая тетрадь». Один запрос видит только свой уклад:
    по математике первый нашёл 3 тетради, второй 10, и тетрадь Ткачёвой к
    нынешнему учебнику пятого класса была видна ТОЛЬКО второму. Поэтому
    спрашивается и то и другое.

    `kind` выбирает слово: тетрадь или сборник тестов. Больше между ними
    разницы нет — обе книги ищутся к предмету и классу.
    """
    word = COMPANION_WORDS[kind]
    stem = " ".join(_stem(part) for part in _fold(subject).split())
    tail = f" {grade} класс" if grade else ""
    return [f"{word} {stem}{tail}", f"{stem}{tail} {word}"]


def rank_by_author(candidates: list[Candidate], authors: str | None) -> list[Candidate]:
    """Кандидаты, где стоит фамилия автора, — выше остальных.

    Сравнение по основе, а не по слову целиком: в каталоге фамилия склоняется,
    и склоняется по-разному. «Виленкин» входит в «Виленкина» сам, а вот
    «Ладыженская» в «Ладыженской» уже нет — у женских фамилий меняется не
    хвост, а окончание, и нужная тетрадь к учебнику Ладыженской оставалась
    четвёртой строкой (замер на живом 2026-09-15).

    Сортировка устойчивая, поэтому внутри каждой группы порядок каталога
    сохраняется — он осмысленный, это порядок релевантности.
    """
    words = _fold((authors or "").strip()).split()
    if not words:
        return candidates
    surname = _stem(words[0]).casefold()
    return sorted(candidates, key=lambda item: surname not in _fold(item.title).casefold())


def find(
    title: str,
    authors: str | None = None,
    grade: int | None = None,
    kind: str = "textbook",
    isbn: str | None = None,
) -> list[Candidate]:
    """Найти книгу, спускаясь по лесенке запросов до первой непустой выдачи.

    Второй запрос уходит только тогда, когда первый ничего не нашёл: у
    точного запроса выдача короткая и верная, и разбавлять её общей незачем.
    """
    for query in build_queries(title, authors, grade, kind, isbn):
        found = search(query)
        if found:
            return rank_by_author(found, authors)
    return []


def find_companion(
    subject: str,
    authors: str | None = None,
    grade: int | None = None,
    kind: str = "workbook",
) -> list[Candidate]:
    """Найти книгу-спутник к предмету — тетрадь или сборник тестов. Сетевой вызов.

    Отдельно от `find`, потому что ищется не эта книга, а СОСЕДНЯЯ к ней:
    запрос собирается из предмета и класса, а название и автор учебника
    только поднимают нужного кандидата — в заголовке тетради пишут, к какому
    учебнику она («к учебнику Виленкина Н.Я.»).

    Выдачи обеих формулировок складываются, а не перебираются до первой
    непустой, как в `find`: они видят РАЗНЫЕ уклады заголовка, и остановка на
    первой непустой прятала бы весь второй уклад — по математике это ровно та
    тетрадь, которая подходит к нынешнему учебнику.
    """
    found: dict[str, Candidate] = {}
    for query in companion_queries(subject, grade, kind):
        for candidate in search(query):
            found.setdefault(candidate.url, candidate)
    return rank_by_author(list(found.values()), authors)[:MAX_CANDIDATES]


@dataclass(frozen=True)
class Look:
    """Что видно на странице кандидата: файлы и подтверждение издания."""

    file_urls: tuple[str, ...]
    isbn_matches: bool


def _web_url(url: str) -> urllib.parse.ParseResult | None:
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in ("http", "https") or not parsed.hostname
        or parsed.username is not None or parsed.password is not None or port == 0
    ):
        return None
    return parsed


def from_catalogue(url: str) -> bool:
    """Адрес принадлежит каталогу — ему самому или его зеркалу файлов.

    Страницы книг живут на `11klasov.net`, файлы на `so.11klasov.net`, и оба
    адреса сервис получает от самого каталога, а не от человека. Список хостов
    поэтому закрыт: осматривать страницы сервис соглашается только у того
    источника, который сам и опрашивает, — на любой другой он пошёл бы по
    ссылке, найденной в чужом html.

    Окно между проверкой имени и соединением этот список больше не закрывает —
    его закрывает `_connect_public`, проверяющий адрес в момент подключения.
    """
    parsed = _web_url(url)
    if parsed is None:
        return False
    host = parsed.hostname.casefold()
    return any(host == known or host.endswith(f".{known}") for known in CATALOGUE_HOSTS)


def look_at(page_url: str, isbn: str | None) -> Look:
    """Открыть страницу кандидата: какие файлы на ней и та ли это книга.

    Совпадение названия изданием не является. У одного учебника бывает
    несколько вёрсток с разной нумерацией задач, и различает их только ISBN —
    поэтому сам он и заведён отдельным полем. Заголовок «Математика. 5 класс»
    одинаков у всех, размер и подпись `%PDF` про редакцию не говорят ничего.

    Осматриваются только страницы каталога. Адрес кандидата сервис берёт из
    его же выдачи, человек сюда ничего не вводит, и сужать здесь нечего —
    зато лишний хост в этом месте означал бы запрос по чужому адресу от имени
    сервера.
    """
    if not from_catalogue(page_url):
        raise Invalid("Эта ссылка не из каталога учебников — страница не открывается.")
    page = _fetch_text(page_url)
    return Look(
        file_urls=tuple(direct_files(page)),
        isbn_matches=bool(isbn) and _mentions_isbn(page, isbn),
    )


def _mentions_isbn(page: str, isbn: str) -> bool:
    """ISBN со страницы, как бы он там ни был расставлен дефисами."""
    wanted = re.sub(r"[^0-9Xx]", "", isbn or "").upper()
    if len(wanted) not in (10, 13):
        return False
    return wanted in re.sub(r"[^0-9Xx]", "", page).upper()


def _public_address(text: str) -> bool:
    """Адрес смотрит наружу. Приватный, петлевой, link-local, зарезервированный — нет."""
    address = ipaddress.ip_address(text)
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_global and not (
        address.is_multicast or address.is_reserved or getattr(address, "is_site_local", False)
    )


def is_public_url(url: str) -> bool:
    """Ссылка ведёт наружу, а не внутрь дома. Ранний отказ, ещё до соединения.

    Ссылки из формы могут указывать только на публичные ресурсы.

    Сама по себе она НЕ гарантия: разрешённое здесь имя разрешается заново при
    соединении и может ко второму разу указывать внутрь дома. Гарантию даёт
    `_connect_public` — там адрес и проверяется, и используется. Здесь остаётся
    понятный отказ родителю до всякой сети.
    """
    parsed = _web_url(url)
    if parsed is None:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except (socket.gaierror, UnicodeError):
        return False
    return bool(infos) and all(_public_address(info[4][0]) for info in infos)


def _connect_public(address, *args, **kwargs) -> socket.socket:
    """Соединяться ТЕМ адресом, который проверили.

    Соединение использует тот же адрес, который прошёл проверку.

    Это работает и для перехода по редиректу: у нового адреса соединение своё.
    """
    host, port = address[0], address[1]
    failure: OSError | None = None
    addresses = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    if any(not _public_address(found) for found in addresses):
        raise Invalid("Ссылка ведёт на адрес внутри дома — такой файл не скачиваем.")
    for found in addresses:
        try:
            return socket.create_connection((found, port), *args, **kwargs)
        except OSError as error:
            failure = error
    raise failure or OSError(f"имя {host} не разрешается ни в один адрес")


class _PublicHTTPConnection(http.client.HTTPConnection):
    """Соединение, проверяющее адрес в тот момент, когда по нему идёт запрос."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """То же для TLS. Имя хоста остаётся именем: по нему идут SNI и проверка сертификата."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(_PublicHTTPConnection, request)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_PublicHTTPSConnection, request, context=self._context)


class PublicOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Проверяет адрес на каждом переходе."""

    max_redirections = 5

    def http_error_302(self, request, fp, code, msg, headers):
        # urllib дочитывает тело целиком перед переходом. На каждое
        # соединение здесь отдельный запрос, поэтому достаточно закрыть его.
        fp.close()
        try:
            return super().http_error_302(request, BytesIO(), code, msg, headers)
        except ValueError as error:
            raise Invalid("Ссылка перенаправляет на некорректный адрес.") from error

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if not is_public_url(newurl):
            raise Invalid(
                "Ссылка перенаправляет на внутренний адрес — такой файл не скачиваем."
            )
        return super().redirect_request(request, fp, code, msg, headers, newurl)


# Каталоги нередко отдают книгу как `application/octet-stream`, и отвергать её
# по одному заголовку значило бы отказываться от верных файлов. Поэтому решает
# не заголовок, а первые байты: страницу сайта они отсеивают. Исправность
# самого PDF подпись не доказывает — её проверяет разборщик в `attach_file`, до
# подмены прежнего файла.
_MAYBE_PDF = ("application/pdf", "application/octet-stream", "binary/octet-stream", "")


def check_pdf(head: bytes, content_type: str) -> None:
    """Это действительно PDF, а не страница с правильным заголовком."""
    kind = content_type.split(";")[0].strip().lower()
    if kind not in _MAYBE_PDF:
        raise Invalid("По этой ссылке не PDF, а страница сайта.")
    if not head.startswith(b"%PDF"):
        raise Invalid("Файл по этой ссылке не открывается как PDF.")


def _opener() -> urllib.request.OpenerDirector:
    """Свой opener: cookie каталога, проверка адреса на каждом переходе и при соединении.

    Cookie нужна потому, что кнопка скачивания отдаёт файл только сессии,
    открывавшей страницу книги. Редирект проверяется по ссылке, а соединение
    использует проверенный адрес.
    """
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        PublicOnlyRedirects(),
        _PublicHTTPHandler(),
        _PublicHTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    opener.addheaders = [("User-Agent", AGENT)]
    return opener


def _same_site(first: str, second: str) -> bool:
    """Оба адреса принадлежат одному из известных доменов каталога."""
    first_url, second_url = _web_url(first), _web_url(second)
    if first_url is None or second_url is None:
        return False
    first_host, second_host = first_url.hostname.casefold(), second_url.hostname.casefold()
    return any(
        (first_host == known or first_host.endswith(f".{known}"))
        and (second_host == known or second_host.endswith(f".{known}"))
        for known in CATALOGUE_HOSTS
    )


def _page_beside(url: str, page_url: str) -> str:
    """Адрес страницы книги на том хосте, что раздаёт файл.

    Каталог живёт на двух именах: страницы книг — на `11klasov.net`, файлы —
    на зеркале `so.11klasov.net`, и кнопка скачивания отдаёт PDF только тогда,
    когда `Referer` указывает на ЕЁ хост. Замер 2026-09-15: с `Referer` на
    `11klasov.net` тот же адрес вернул html, с `Referer` на `so.11klasov.net`
    — PDF на 10.6 МБ; cookie в обоих случаях была одна и та же (её домен
    `.11klasov.net` покрывает оба имени), так что дело именно в `Referer`.

    Хост подменяется только внутри одного сайта: чужой адрес остаётся как
    есть и дальше проходит обычную проверку `is_public_url`.
    """
    if not _same_site(url, page_url):
        return page_url
    file_at = urllib.parse.urlparse(url)
    page_at = urllib.parse.urlparse(page_url)
    if file_at.hostname == page_at.hostname:
        return page_url
    return page_at._replace(scheme=file_at.scheme, netloc=file_at.netloc).geturl()


def _remaining(deadline: float | None, limit: float) -> float:
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Invalid("Истекло время скачивания частей. Выберите нужную часть отдельно.")
    return min(limit, remaining)


def fetch_pdf_to(
    url: str, target: Path, *, page_url: str | None = None, deadline: float | None = None,
) -> int:
    """Скачать PDF по ссылке в файл. Возвращает размер. Сетевой вызов.

    `page_url` — страница книги, с которой взята ссылка. Каталог отдаёт файл
    только сессии, эту страницу открывавшей: без cookie возвращается html.

    Ответ течёт кусками сразу на диск, а не собирается в память: на хосте
    свободен примерно гигабайт, а верхняя граница файла — двести мегабайт, и
    подменённый архив на этой границе занимал бы пятую часть всей памяти
    машины. Чтение обрывается на границе, а не проверяется после.
    """
    if not is_public_url(url):
        raise Invalid("Такую ссылку скачать нельзя — нужен обычный адрес в интернете.")
    if page_url:
        page_url = _page_beside(url, page_url)
        if not is_public_url(page_url):
            raise Invalid("Такую ссылку скачать нельзя — нужен обычный адрес в интернете.")

    opener = _opener()
    headers = {"User-Agent": AGENT}
    size = 0
    try:
        if page_url:
            # Открываем страницу книги ровно за cookie: тело не нужно.
            with opener.open(
                urllib.request.Request(page_url, headers=headers),
                timeout=_remaining(deadline, SEARCH_TIMEOUT),
            ):
                pass
            headers["Referer"] = page_url

        request = urllib.request.Request(url, headers=headers)
        with (
            opener.open(request, timeout=_remaining(deadline, DOWNLOAD_TIMEOUT)) as answer,
            target.open("wb") as file,
        ):
            head = answer.read(8)
            check_pdf(head, answer.headers.get("Content-Type", ""))
            file.write(head)
            size = len(head)
            read = getattr(answer, "read1", answer.read)
            while True:
                _remaining(deadline, DOWNLOAD_TIMEOUT)
                chunk = read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_PDF_BYTES:
                    raise Invalid("Файл больше 200 МБ — это не школьный учебник.")
                file.write(chunk)
            # HTTPResponse.read(n) может вернуть EOF без исключения, хотя
            # в объявленной длине ответа остались непрочитанные байты.
            if getattr(answer, "length", None):
                raise Invalid("Файл скачался не полностью. Попробуйте ещё раз.")
            _remaining(deadline, DOWNLOAD_TIMEOUT)
    except (OSError, http.client.HTTPException) as error:
        log.warning("файл не скачался (%s)", type(error).__name__)
        raise Invalid("Файл по этой ссылке не скачался. Попробуйте другой.") from error

    if size < MIN_PDF_BYTES:
        raise Invalid("Файл слишком мал для книги — похоже, это не она.")
    return size


def attach_from_url(
    conn,
    textbook_id: int,
    url: str,
    files_root: Path,
    moment: datetime,
    *,
    page_url: str | None = None,
) -> None:
    """Скачать книгу и приложить её к записи — как если бы файл прислали формой.

    Дальше книга ничем не отличается от приложенной руками: тот же `attach_file`,
    тот же разбор. Скан без текстового слоя так же честно объявляется сканом —
    файл при этом остаётся приложенным, со статусом `failed`, и родителю это
    видно на экране. Поэтому `Invalid` от разбора здесь гасится: файл уже на
    месте, и 400 вместо карточки был бы неправдой.
    """
    from app.textbooks.store import attach_file, parse_file

    identity = record_identity(conn, "textbook", textbook_id)
    with _staged_pdf(conn, url, page_url) as staged:
        target = attach_file(
            conn, textbook_id, staged, files_root, moment, expected_identity=identity,
        )
        try:
            parse_file(
                conn, textbook_id, moment, source=staged, expected_path=target,
                expected_identity=identity,
            )
        except Invalid:
            # Скан: `parse_file` уже записал `parse_status = 'failed'`.
            log.info("книга %s приложена без текстового слоя", textbook_id)


@contextmanager
def _staged_pdf(
    conn: sqlite3.Connection, url: str, page_url: str | None, *, deadline: float | None = None,
) -> Iterator[Path]:
    database = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    with tempfile.TemporaryDirectory(prefix="book-download-", dir=database.parent) as temp:
        staged = Path(temp) / "download.pdf"
        fetch_pdf_to(url, staged, page_url=page_url, deadline=deadline)
        yield staged


def attach_companion_parts(
    conn: sqlite3.Connection, subject_id: int, parts: list[tuple[str, str]],
    files_root: Path, moment: datetime,
    *, kind: str, page_url: str, companion_of: int | None,
) -> None:
    """Опубликовать все части только после проверки, разбора и копирования PDF."""
    from app.clock import now
    from app.deletion import publish_file_lease
    from app.textbooks.store import add_textbook, copy_pdf, discard_files, identity_of, read_pdf, save_pdf_text

    if not 1 <= len(parts) <= MAX_COMPANION_PARTS:
        raise Invalid(f"За раз можно приложить до {MAX_COMPANION_PARTS} частей. Выберите нужную часть.")
    subject_identity = record_identity(conn, "subject", subject_id)
    companion_identity = None
    companion_version = None
    if companion_of is not None:
        companion_identity = record_identity(conn, "textbook", companion_of)
        parent = conn.execute(
            "SELECT * FROM textbook WHERE id = ? AND subject_id = ?", (companion_of, subject_id),
        ).fetchone()
        if parent is None:
            raise NotFound("Такого учебника в этом предмете нет.")
        companion_version = identity_of(parent)

    prepared = []
    copied = []
    deadline = time.monotonic() + COMPANION_TIMEOUT
    try:
        for title, url in parts:
            with _staged_pdf(conn, url, page_url, deadline=deadline) as staged:
                target, pages = copy_pdf(conn, staged, files_root, moment, prefix="companion")
                copied.append(target)
                prepared.append((title, target, pages, read_pdf(staged)))

        _remaining(deadline, COMPANION_TIMEOUT)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if subject_identity != record_identity(conn, "subject", subject_id):
                raise Conflict("Предмет изменился. Откройте настройки ученика заново.")
            if companion_of is not None:
                current = conn.execute("SELECT * FROM textbook WHERE id = ?", (companion_of,)).fetchone()
                if (
                    current is None or current["subject_id"] != subject_id
                    or companion_identity != record_identity(conn, "textbook", companion_of)
                    or companion_version != identity_of(current)
                ):
                    raise Conflict("Учебник изменился. Подберите тетрадь для нового издания.")
            for title, target, pages, parsed in prepared:
                publish_file_lease(conn, target, moment=now())
                book_id = add_textbook(conn, subject_id, title, kind=kind, commit=False)
                conn.execute(
                    "UPDATE textbook SET file_path = ?, page_count = ?, companion_of = ?,"
                    " companion_source = ?, companion_stamp = ? WHERE id = ?",
                    (str(target), pages, companion_of, page_url if companion_of else None,
                     companion_version, book_id),
                )
                save_pdf_text(conn, book_id, parsed, moment)
    except BaseException:
        discard_files(conn, copied)
        raise
