import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def cheap_password_hashing(monkeypatch):
    """Ослабленный scrypt на время тестов — иначе быстрый набор упирается в CPU.

    Боевые параметры подобраны так, чтобы одна проверка стоила около 100 мс;
    в наборе проверок под сотню, и они одни съедали почти весь бюджет в 60
    секунд. Ослабляется ТОЛЬКО стоимость: и формат хэша, и путь проверки
    остаются теми же, а `test_production_scrypt_parameters_are_strong`
    сторожит боевое значение.
    """
    monkeypatch.setattr("app.accounts.SCRYPT_N", 2**8)


@pytest.fixture
def settings_env(tmp_path, monkeypatch):
    # Каталог файлов создаётся здесь, а не пробой готовности: на хосте его
    # заводят один раз руками, с проверкой записи от `teacher` (deploy/install.md).
    # Проба только наблюдает — иначе опечатка в пути молча создавала бы чужой
    # каталог на шаре и отчитывалась «files в порядке».
    (tmp_path / "files").mkdir()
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


@pytest.fixture(autouse=True)
def reset_login_throttle():
    """Счётчики перебора живут в модуле — один процесс на весь прогон.

    Без сброса тест, исчерпавший попытки для логина «mama», блокирует её на
    пять минут, и все следующие тесты входа падают с 429 по причине, к их
    предмету не относящейся.
    """
    yield
    try:
        from app.web import auth
    except ImportError:
        return
    auth._LOGIN_THROTTLE.clear()
    auth._ADDRESS_THROTTLE.clear()
    auth._GLOBAL_THROTTLE.clear()


@pytest.fixture(autouse=True)
def reset_share_probes():
    """Пробы шары — состояние модуля, как и счётчики перебора.

    Поток, повисший на «шаре» в одном тесте, не даёт запустить новую пробу с
    тем же именем — и следующий тест получал бы degraded по причине, к его
    предмету не относящейся.
    """
    yield
    try:
        from app import health
    except ImportError:
        return
    with health._probes_lock:
        health._probes_in_flight.clear()


@pytest.fixture
def conn_factory(settings_env):
    from contextlib import closing

    from app.config import get_settings
    from app.db import connect

    def factory():
        return closing(connect(get_settings().db_path))

    return factory


@pytest.fixture
def accounts(client, conn_factory):
    """Ребёнок #1 со своим входом и родитель. client первым — он мигрирует базу.

    Вход ученика не заводится отдельной строкой: он часть самого ученика и
    создаётся вместе с ним одной транзакцией.
    """
    from datetime import UTC, datetime

    from app.accounts import create_account
    from app.profile.store import add_child

    now = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)
    with conn_factory() as conn:
        # Родитель первым: его `account.id` = 1, и тесты, которые правят именно
        # родительский вход, не зависят от порядка появления детей.
        create_account(conn, "mama", "секрет-родителя", role="parent", child_id=None, now=now)
        add_child(conn, "Старший", grade=5, login="syn", password="пароль-сына", now=now)


@pytest.fixture
def parent_login(client, accounts):
    def login():
        return client.post("/login", data={"login": "mama", "password": "секрет-родителя"})

    return login


@pytest.fixture
def child_login(client, accounts):
    def login():
        return client.post("/login", data={"login": "syn", "password": "пароль-сына"})

    return login
