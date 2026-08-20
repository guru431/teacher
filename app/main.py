from fastapi import FastAPI

from app.config import get_settings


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

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
