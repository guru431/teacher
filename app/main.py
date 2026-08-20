from fastapi import Depends, FastAPI

from app.config import get_settings
from app.db import connect, migrate
from app.web import auth
from app.web.deps import MIGRATIONS


def create_app() -> FastAPI:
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

    app.include_router(auth.router)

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
