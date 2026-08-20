from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.db import connect, migrate
from app.web import auth, routes_child, routes_parent
from app.web.deps import MIGRATIONS

STATIC_DIR = Path(__file__).parent / "web" / "static"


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
    startup_conn = connect(get_settings().db_path)
    migrate(startup_conn, MIGRATIONS)
    startup_conn.close()

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(auth.router)
    app.include_router(routes_parent.router)
    app.include_router(routes_child.router)

    # /health — единственный анонимный роут кроме входа: он нужен проверке
    # деплоя и не отдаёт никаких данных.
    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/parent/", dependencies=[Depends(auth.require_parent)])
    def parent_home() -> dict[str, str]:
        return {"section": "parent"}

    return app


app = create_app()
