import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    db_path: Path
    files_root: Path
    backup_dir: Path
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

    files_root = Path(os.environ["TEACHER_FILES_ROOT"])

    return Settings(
        db_path=Path(os.environ["TEACHER_DB_PATH"]),
        files_root=files_root,
        # По умолчанию — на шаре рядом с файлами: копия на том же диске, что и
        # оригинал, не переживает потерю диска ВМ, а это единственная копия
        # семейных данных.
        backup_dir=Path(os.environ.get("TEACHER_BACKUP_DIR", str(files_root / "backups"))),
        session_secret=secret,
        socket_path=os.environ.get("TEACHER_SOCKET", "/run/teacher/web.sock"),
        # Префикс, под которым Apache публикует приложение. На своём поддомене
        # (teacher.example.com, с 2026-10-21) его нет — пустой, как и в тестах.
        base_path=os.environ.get("TEACHER_BASE_PATH", "").rstrip("/"),
        secure_cookies=os.environ.get("TEACHER_SECURE_COOKIES", "1") == "1",
    )
