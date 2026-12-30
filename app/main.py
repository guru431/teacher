import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.clock import now
from app.config import get_settings
from app.db import connect, migrate
from app.errors import Conflict, Invalid, NotFound, translate_integrity_error
from app.health import backup_state, readiness_problems
from app.web import auth, routes_child, routes_parent, routes_tutor
from app.web.deps import MIGRATIONS, template_globals

STATIC_DIR = Path(__file__).parent / "web" / "static"
TEMPLATES_DIR = Path(__file__).parent / "web" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Файл книги — единственное, что кэшируется у вошедшего: просмотрщик ходит за
# страницами Range-запросами, и с no-store часть браузеров перекачивает
# двадцатимегабайтный учебник на каждый прыжок по оглавлению. `private`
# обязателен: между браузером и сервисом стоит Apache, а `public` разрешил бы
# ему держать чужую книгу. Путь ищется, а не сверяется с начала строки: под
# префиксом (TEACHER_BASE_PATH) адрес начинается с него.
BOOK_FILE = re.compile(r"/child/\d+/book/\d+/file$")


def _comes_from_elsewhere(request: Request) -> bool:
    """Запрос отправлен страницей чужого сайта?

    Оба заголовка необязательны: `Sec-Fetch-Site` шлют только браузеры,
    `Origin` — не все и не всегда. Отсутствие обоих не считается уликой,
    иначе отвалятся curl и монитор, у которых cookie взяться неоткуда.
    Значение `none` — это набранный руками адрес, а не чужая страница.

    Когда `Sec-Fetch-Site` есть, решает он один, а `Origin` уже не смотрится.
    Заголовок ставит сам браузер, и подделать его со страницы нельзя — он
    ровно для этого и придуман, тогда как `Origin` у формы зависит ещё и от
    referrer-политики. Мы ставим `Referrer-Policy: no-referrer` (и в
    приложении, и в vhost), а Firefox распространяет её на `Origin` формы и
    шлёт `null` — Chrome и Safari так не делают. Прежний порядок сравнивал
    этот `null` с хостом и объявлял чужой нашу же форму входа: 06.09.2026 в
    журнале Apache каждый POST /teacher/login из Firefox 154 отвечал 403 при
    живом сервисе и верном пароле, а curl в это же время входил нормально —
    он `Origin` не шлёт вовсе.
    """
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none")

    origin = request.headers.get("origin")
    if origin is None:
        return False
    try:
        source = urlsplit(origin)
        # ASGI уже учитывает схему, переданную доверенным прокси.
        target = request.url
        if (
            source.scheme != target.scheme
            or source.hostname is None
            or source.hostname != target.hostname
            or source.username is not None
            or source.path
            or source.query
            or source.fragment
        ):
            return True
        default_port = {"http": 80, "https": 443}.get(target.scheme)
        source_port = source.port if source.port is not None else default_port
        target_port = target.port if target.port is not None else default_port
        return source_port != target_port
    except ValueError:
        return True


def _error_page(
    request: Request, status_code: int, detail: str, *, back_to_login: bool = False
):
    """Страница ошибки. Кнопка ведёт туда, где человеку что-то доступно.

    `back_to_login` ставится, когда сессии нет или она больше не действует:
    наличия cookie для этого мало. Cookie остаётся в браузере и после смены
    пароля, и после удаления учётной записи, и по истечении срока — а `/` в
    любом из этих случаев отвечает тем же отказом, что привёл сюда.
    """
    settings = get_settings()
    home = not back_to_login and auth.COOKIE_NAME in request.cookies
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "status_code": status_code,
            "detail": detail,
            "back_href": settings.base_path + ("/" if home else "/login"),
            "back_label": "Вернуться в учебную" if home else "Вернуться ко входу",
            **template_globals(),
        },
        status_code=status_code,
    )


def _wants_html(request: Request) -> bool:
    """Запрос от браузера, а не от монитора или curl."""
    return "text/html" in request.headers.get("accept", "")


def create_app() -> FastAPI:
    # root_path — префикс, под которым Apache публикует приложение (на
    # teacher.example.com пустой); префикс он НЕ срезает. openapi_url=None: docs_url/redoc_url убирают только Swagger и
    # ReDoc, а /openapi.json остаётся и отдаёт схему со всеми роутами всему
    # интернету.
    app = FastAPI(
        title="teacher",
        root_path=get_settings().base_path,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # Миграции — один раз при старте, а не в зависимости на каждый запрос:
    # иначе два параллельных первых запроса гонятся за одной и той же
    # миграцией и второй падает. В тестах корректно: фикстура client создаёт
    # приложение уже после подмены переменных окружения.
    settings = get_settings()
    with closing(connect(settings.db_path)) as startup_conn:
        migrate(
            startup_conn,
            MIGRATIONS,
            backup_dir=settings.backup_dir,
            backup_max_copies=settings.backup_max_copies,
        )

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(auth.router)
    app.include_router(routes_parent.router)
    app.include_router(routes_tutor.router)
    app.include_router(routes_child.router)

    @app.exception_handler(StarletteHTTPException)
    def http_error(request: Request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else "Что-то пошло не так"
        return _error_page(request, exc.status_code, detail)

    # Сессии нет или она больше не действует. Браузеру — сразу форма входа, и
    # cookie удаляется: держать недействительную незачем, а её наличие ещё и
    # решало, куда вести кнопку на странице ошибки. Всем остальным (монитор,
    # curl) — честный 403: их редирект на HTML-страницу только запутает.
    @app.exception_handler(auth.SessionInvalid)
    def session_invalid(request: Request, exc: auth.SessionInvalid):
        if _wants_html(request):
            response = RedirectResponse(
                get_settings().base_path + "/login", status_code=303
            )
        else:
            response = _error_page(request, 403, str(exc), back_to_login=True)
        response.delete_cookie(auth.COOKIE_NAME, path=auth.cookie_path())
        return response

    @app.exception_handler(RequestValidationError)
    def validation_error(request: Request, _exc: RequestValidationError):
        return _error_page(
            request,
            422,
            "Проверьте заполненные поля — одно из значений не удалось прочитать.",
        )

    # Ожидаемые ошибки ввода — это 400/404/409, а не 500. Текст доменной
    # ошибки написан для человека и показывается как есть; текст SQLite —
    # никогда: он выдаёт имена таблиц и полей наружу.
    @app.exception_handler(Invalid)
    def invalid_input(request: Request, exc: Invalid):
        return _error_page(request, 400, str(exc))

    @app.exception_handler(NotFound)
    def not_found(request: Request, exc: NotFound):
        return _error_page(request, 404, str(exc))

    @app.exception_handler(Conflict)
    def conflict(request: Request, exc: Conflict):
        return _error_page(request, 409, str(exc))

    @app.exception_handler(sqlite3.IntegrityError)
    def integrity_error(request: Request, exc: sqlite3.IntegrityError):
        status_code, detail = translate_integrity_error(exc)
        return _error_page(request, status_code, detail)

    # Форма входа — единственный анонимный роут, который что-то принимает.
    # Проверка по Content-Length отсекает большое тело до чтения; запрос без
    # длины (chunked) закрывает `LimitRequestBody` в Apache — см.
    # deploy/apache-vhost.conf.
    @app.middleware("http")
    async def limit_login_body(request: Request, call_next) -> Response:
        if request.method == "POST" and request.url.path.endswith("/login"):
            declared = request.headers.get("content-length", "0")
            if declared.isdigit() and int(declared) > auth.MAX_LOGIN_BODY:
                return _error_page(request, 413, "Слишком большой запрос.")
        return await call_next(request)

    # Изменяющий запрос, пришедший с чужой страницы, отвергается до роутера.
    # Сегодня cross-site POST не доносит cookie только из-за SameSite=Lax, а
    # это целиком на совести браузера; Sec-Fetch-Site и Origin шлют те же
    # браузеры и стоят десяток строк — второй замок на той же двери.
    #
    # Запросы с другого поддомена того же сайта также отвергаются.
    @app.middleware("http")
    async def reject_cross_origin_writes(request: Request, call_next) -> Response:
        if request.method not in SAFE_METHODS and _comes_from_elsewhere(request):
            return _error_page(request, 403, "Запрос пришёл с чужой страницы.")
        return await call_next(request)

    # Страницы с именами детей не должны оседать в кэше браузера общего
    # планшета и в промежуточных кэшах: выход из учётной записи удаляет
    # cookie, но не ранее сохранённый HTML. Статика, наоборот, versioned
    # (?v=…), поэтому кэшируется надолго.
    #
    # Надолго — только удавшийся ответ. В окно выкладки, между `rm -rf app` и
    # `cp -a`, статики на диске нет, и планшет запоминал HTML-страницу ошибки
    # под адресом стилей на год вперёд. 304 сюда же: этим ответом браузер
    # продлевает уже сохранённый файл, и `no-store` заставил бы его выбросить.
    @app.middleware("http")
    async def cache_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        if "/static/" in request.url.path and response.status_code in (200, 304):
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        elif BOOK_FILE.search(request.url.path) and response.status_code in (200, 206, 304):
            response.headers.setdefault("Cache-Control", "private, max-age=3600")
        else:
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Pragma"] = "no-cache"
        # Скрипт на страницах ровно один — `/static/app.js` (запись голоса
        # микрофоном и имя выбранного файла), и он подключается файлом со
        # своего адреса. `default-src 'self'` это разрешает, а любой inline —
        # запрещает: внедрённый в разметку код остаётся неисполнимым.
        # frame-ancestors — второй замок на той же двери, что и SameSite=Lax:
        # cookie в чужой iframe не уходит, но и кадра теперь не будет.
        # Книга встраивается только на страницах этого origin.
        #
        # `media-src` с `blob:` — ровно для того, чтобы ребёнок мог послушать
        # свою запись до отправки: проигрыватель получает `URL.createObjectURL`
        # от файла, который ещё никуда не уходил. Под `default-src 'self'`
        # браузер это запрещал, и кнопка «послушай, прежде чем отправлять»
        # показывала неработающий проигрыватель. Скриптов и кадров послабление
        # не касается: `blob:` разрешён только для медиа.
        #
        # Часть этого уже ставит vhost (проверено 2026-09-05 на живом:
        # `Strict-Transport-Security: max-age=15768000; includeSubDomains; preload`,
        # `nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: SAMEORIGIN`).
        # Приложение всё равно ставит своё: чужой конфиг может поменяться, а
        # значения выбраны те же, чтобы два источника не спорили о разном.
        # HSTS остаётся за Apache — он и владеет TLS.
        framed_by = "'self'" if BOOK_FILE.search(request.url.path) else "'none'"
        response.headers.setdefault(
            "Content-Security-Policy",
            f"default-src 'self'; media-src 'self' blob:; frame-ancestors {framed_by}; "
            "base-uri 'none'; form-action 'self'",
        )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    # /health и /ready — единственные анонимные роуты кроме входа. /health
    # дешёвый: он отвечает «процесс жив». /ready трогает БД и шару и потому
    # ловит поломки, при которых процесс жив, а сервис бесполезен.
    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready(response: Response) -> dict[str, object]:
        settings = get_settings()
        problems = readiness_problems(
            settings.db_path,
            settings.files_root,
            MIGRATIONS,
            backup=backup_state(settings.backup_dir, now()),
        )
        if problems:
            response.status_code = 503
            return {"status": "degraded", "problems": problems}
        return {"status": "ok", "problems": []}

    @app.get("/parent/", dependencies=[Depends(auth.require_parent)])
    def parent_home() -> RedirectResponse:
        return RedirectResponse(
            get_settings().base_path + "/parent/children", status_code=303
        )

    return app


app = create_app()
