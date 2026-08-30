import sqlite3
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
from app.errors import Conflict, Invalid, NotFound
from app.health import readiness_problems
from app.web import auth, routes_child, routes_parent
from app.web.deps import MIGRATIONS, template_globals

STATIC_DIR = Path(__file__).parent / "web" / "static"
TEMPLATES_DIR = Path(__file__).parent / "web" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _comes_from_elsewhere(request: Request) -> bool:
    """Запрос отправлен страницей чужого сайта?

    Оба заголовка необязательны: `Sec-Fetch-Site` шлют только браузеры,
    `Origin` — не все и не всегда. Отсутствие обоих не считается уликой,
    иначе отвалятся curl и монитор, у которых cookie взяться неоткуда.
    Значение `none` — это набранный руками адрес, а не чужая страница.
    """
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return True

    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if origin is None or host is None:
        return False
    return urlsplit(origin).netloc.casefold() != host.casefold()


def _error_page(request: Request, status_code: int, detail: str):
    settings = get_settings()
    has_session = auth.COOKIE_NAME in request.cookies
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "status_code": status_code,
            "detail": detail,
            "back_href": settings.base_path + ("/" if has_session else "/login"),
            "back_label": "Вернуться в учебную" if has_session else "Вернуться ко входу",
            **template_globals(),
        },
        status_code=status_code,
    )


def _translate_integrity_error(exc: sqlite3.IntegrityError) -> tuple[int, str]:
    """Ошибка ограничения БД → код и понятная фраза, без единого слова из SQL.

    Ограничения — часть контракта («один вход на ребёнка», «одна текущая
    глава»), и попасть в них можно обычным вводом, а не только ошибкой в коде.
    """
    text = str(exc).lower()
    if "unique" in text and "account.login" in text:
        return 409, "Такой логин уже занят — придумайте другой."
    if "unique" in text and "account.child_id" in text:
        return 409, "У этого ученика уже есть свой вход."
    if "unique" in text:
        return 409, "Такая запись уже есть."
    if "foreign key" in text:
        return 400, "Выбранной записи больше нет — обновите страницу и попробуйте снова."
    return 400, "Эти данные не удалось сохранить: проверьте заполненные поля."


def create_app() -> FastAPI:
    # root_path — префикс, под которым Apache публикует приложение; префикс он
    # НЕ срезает. openapi_url=None: docs_url/redoc_url убирают только Swagger и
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
    startup_conn = connect(settings.db_path)
    # Копия перед миграцией — локальная и рядом с базой: шара может быть
    # недоступна ровно в тот момент, когда сервис поднимается.
    migrate(startup_conn, MIGRATIONS, backup_dir=settings.db_path.parent / "backups")
    startup_conn.close()

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(auth.router)
    app.include_router(routes_parent.router)
    app.include_router(routes_child.router)

    @app.exception_handler(StarletteHTTPException)
    def http_error(request: Request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else "Что-то пошло не так"
        return _error_page(request, exc.status_code, detail)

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
        status_code, detail = _translate_integrity_error(exc)
        return _error_page(request, status_code, detail)

    # Форма входа — единственный анонимный роут, который что-то принимает.
    # Проверка по Content-Length отсекает большое тело до чтения; запрос без
    # длины (chunked) закрывает `LimitRequestBody` в Apache — см.
    # deploy/apache-location.conf.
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
    # Соседей по example.com (/other-app/, /other-crm/) это НЕ закрывает и закрыть не
    # может: у них тот же origin. Их страница и cookie получает, и любую нашу
    # страницу читает — вместе с любым токеном внутри неё. Граница между
    # сервисами одного vhost проводится на уровне vhost, а не приложения.
    @app.middleware("http")
    async def reject_cross_origin_writes(request: Request, call_next) -> Response:
        if request.method not in SAFE_METHODS and _comes_from_elsewhere(request):
            return _error_page(request, 403, "Запрос пришёл с чужой страницы.")
        return await call_next(request)

    # Страницы с именами детей не должны оседать в кэше браузера общего
    # планшета и в промежуточных кэшах: выход из учётной записи удаляет
    # cookie, но не ранее сохранённый HTML. Статика, наоборот, versioned
    # (?v=…), поэтому кэшируется надолго.
    @app.middleware("http")
    async def cache_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        if "/static/" in request.url.path:
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        else:
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Pragma"] = "no-cache"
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
            backup_dir=settings.backup_dir,
            moment=now(),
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
