import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    db_path: Path
    files_root: Path
    session_secret: str
    socket_path: str
    base_path: str
    secure_cookies: bool


@lru_cache
def get_settings() -> Settings:
    secret = os.environ["TEACHER_SESSION_SECRET"]

    # Отказ на старте, а не тихая работа с плейсхолдером: с общеизвестным
    # ключом подписи сессию любого пользователя можно подделать, не зная пароля.
    if not secret or secret.startswith("<") or secret == "change-me":
        raise RuntimeError("TEACHER_SESSION_SECRET не задан")

    return Settings(
        db_path=Path(os.environ["TEACHER_DB_PATH"]),
        files_root=Path(os.environ["TEACHER_FILES_ROOT"]),
        session_secret=secret,
        socket_path=os.environ.get("TEACHER_SOCKET", "/run/teacher/web.sock"),
        # base_path может быть пустым (локальный запуск и тесты без прокси).
        base_path=os.environ.get("TEACHER_BASE_PATH", "/teacher").rstrip("/"),
        secure_cookies=os.environ.get("TEACHER_SECURE_COOKIES", "1") == "1",
    )
