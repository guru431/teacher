import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def settings_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TEACHER_DB_PATH", str(tmp_path / "teacher.db"))
    monkeypatch.setenv("TEACHER_FILES_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("TEACHER_SESSION_SECRET", "test-secret")
    # Пустой префикс: в тестах клиент ходит по коротким путям (/parent/...),
    # и cookie с Path=/teacher/ до них просто не долетит — см. Global Constraints.
    monkeypatch.setenv("TEACHER_BASE_PATH", "")
    # Без этого cookie уходит с флагом Secure, TestClient её по http не вернёт,
    # и все тесты входа падают с 403 по причине, не связанной с их предметом.
    monkeypatch.setenv("TEACHER_SECURE_COOKIES", "0")
    return tmp_path


@pytest.fixture
def client(settings_env):
    from app.config import get_settings
    from app.main import create_app

    get_settings.cache_clear()
    return TestClient(create_app())
