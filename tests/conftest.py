import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def _minimal_pdf() -> bytes:
    """Настоящий PDF из одной пустой страницы — 419 байт.

    Именно настоящий, а не «%PDF-1.4» и дальше что угодно: приложенный файл
    теперь открывается разборщиком ДО того, как заменит прежний (иначе
    повреждённый PDF уносил с собой работающую книгу), и подделка через эту
    проверку не проходит — как и не должна.

    Текстового слоя в нём нет, поэтому он же годится тестам про скан.
    """
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>",
        b"<< /Length 8 >>\nstream\nBT ET\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        table,
    )
    return bytes(out)


PDF_BYTES = _minimal_pdf()


def gateway_key() -> str | None:
    """Ключ шлюза для живого прогона: из окружения, иначе из vault.

    Приложение берёт его только из окружения (`app.llm.KEY_ENV`), и на машине,
    где гоняется свип, окружения нет — сервис живёт на другом хосте. Пока тест
    полагался на голый `os.environ`, он падал с «модель не ответила», то есть
    сообщал о поломке сервиса вместо отсутствия ключа: так `teacher` краснел в
    ClaudeTestSweepFull 19.09.2026 при полностью живом шлюзе. Vault — то самое
    место, откуда ключи и разъезжаются по проектам; нет и его (чужая машина) —
    честный skip, а не красный тест.
    """
    from app.llm import KEY_ENV

    key = os.environ.get(KEY_ENV, "").strip()
    if key:
        return key
    vault = Path(".env")
    if not vault.is_file():
        return None
    for line in vault.read_text(encoding="utf-8", errors="replace").splitlines():
        name, _, value = line.partition("=")
        if name.strip() == KEY_ENV:
            return value.strip() or None
    return None


@pytest.fixture(scope="session")
def migrated_template(tmp_path_factory):
    """Один раз мигрированная база, с которой снимаются копии для тестов.

    Схему разворачивает `migrate()` — 70 мс на прогон, а прогонов столько же,
    сколько тестов с фикстурой `client`: треть бюджета быстрого набора уходила
    на повторное применение одних и тех же файлов миграций. Копия файла
    стоит миллисекунду, а результат тот же: `create_app()` всё так же зовёт
    `migrate()`, просто не находит неприменённого.

    Отдельная база на тест остаётся: делится только работа по её созданию.
    """
    from app.db import connect, migrate

    target = tmp_path_factory.mktemp("schema") / "template.db"
    conn = connect(target)
    migrate(conn, MIGRATIONS)
    conn.close()
    return target


class _SqliteWithoutFsync:
    """Модуль `sqlite3` для `app.db`, у которого `connect` не ждёт диска."""

    def __getattr__(self, name):
        return getattr(sqlite3, name)

    @staticmethod
    def connect(*args, **kwargs):
        conn = sqlite3.connect(*args, **kwargs)
        conn.execute("PRAGMA synchronous = OFF")
        return conn


@pytest.fixture(scope="session", autouse=True)
def no_fsync():
    """Базы тестов пишутся без fsync — иначе прогон ждёт диск, а не код.

    Каждый запрос открывает и закрывает свою базу, и на close/commit уходило
    больше половины оставшегося времени быстрого набора, причём с разбросом
    в разы: на загруженной машине одна и та же выборка шла 52–188 с, без fsync —
    44 с (замер 30.09). `synchronous` отвечает только за то, переживёт ли
    запись отключение питания; транзакции, WAL, `secure_delete` и всё, что
    видно процессу, остаются прежними — как и у `cheap_password_hashing`,
    ослаблена лишь цена.

    Подменяется `sqlite3` одного модуля `app.db`: через его `connect` приложение
    открывает рабочую базу. Проверка копий (`app.backup`) открывает файлы
    своим `sqlite3.connect` и не затронута — битая копия падает так же, как
    в бою.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("app.db.sqlite3", _SqliteWithoutFsync())
        yield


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


def _test_env(root: Path, monkeypatch, template: Path) -> None:
    # Каталог файлов создаётся здесь, а не пробой готовности: на хосте его
    # заводят один раз руками, с проверкой записи от `teacher` (deploy/install.md).
    # Проба только наблюдает — иначе опечатка в пути молча создавала бы чужой
    # каталог на шаре и отчитывалась «files в порядке».
    (root / "files").mkdir()
    # Схема — копией с общего шаблона: применять все миграции заново на
    # каждый тест стоило треть бюджета быстрого набора.
    shutil.copyfile(template, root / "teacher.db")
    monkeypatch.setenv("TEACHER_DB_PATH", str(root / "teacher.db"))
    monkeypatch.setenv("TEACHER_FILES_ROOT", str(root / "files"))
    monkeypatch.setenv("TEACHER_SESSION_SECRET", "test-secret")
    # Пустой префикс: в тестах клиент ходит по коротким путям (/parent/...),
    # и cookie с Path=/teacher/ до них просто не долетит — см. Global Constraints.
    monkeypatch.setenv("TEACHER_BASE_PATH", "")
    # Без этого cookie уходит с флагом Secure, TestClient её по http не вернёт,
    # и все тесты входа падают с 403 по причине, не связанной с их предметом.
    monkeypatch.setenv("TEACHER_SECURE_COOKIES", "0")


@pytest.fixture
def settings_env(tmp_path, monkeypatch, migrated_template):
    from app.config import get_settings

    _test_env(tmp_path, monkeypatch, migrated_template)
    # Кэш настроек переживает тест. Без сброса здесь тест без `client` получал
    # базу соседа, а с `tmp_path_retention_policy = "failed"` — пустой файл на
    # месте удалённого каталога (test_db, пара про `conn_factory`).
    get_settings.cache_clear()
    return tmp_path


@pytest.fixture(scope="session")
def shared_app(tmp_path_factory, migrated_template):
    """Одно приложение на весь прогон; база и файлы у каждого теста свои.

    FastAPI 0.141 собирает маршруты лениво — на первом запросе к НОВОМУ
    приложению, с разбором сигнатур и pydantic-схемами всех ~50 роутов. Новое
    приложение на каждый тест стоило больше половины времени быстрого набора
    (профиль 30.09: 140 с из 244).

    Делить можно, потому что приложение ничего не запоминает о запросах:
    путь к базе, каталог файлов и секрет оно читает через `get_settings()` на
    каждом запросе, а фикстура `settings_env` сбрасывает кэш настроек под
    окружение теста. Запекается при сборке только `root_path` — он у всех тестов пустой;
    тест с иным префиксом собирает своё приложение (test_auth). Состояние
    модулей (счётчики перебора, пробы шары) сбрасывают autouse-фикстуры ниже.
    """
    from app.config import get_settings

    with pytest.MonkeyPatch.context() as mp:
        _test_env(tmp_path_factory.mktemp("app"), mp, migrated_template)
        get_settings.cache_clear()
        # Импорт — тоже под окружением: `app.main` собирает приложение ещё
        # при импорте модуля.
        from app.main import create_app

        app = create_app()
    get_settings.cache_clear()
    return app


@pytest.fixture
def client(settings_env, shared_app):
    # Внутри `with` у клиента один цикл событий на весь тест. Без него каждый
    # запрос заводит свой поток с новым циклом, а на Windows это ещё и пара
    # сокетов на цикл: ~20 мс на запрос, 19 с из 50 быстрого набора (замер 30.09).
    with TestClient(shared_app) as test_client:
        yield test_client
    # Подмена зависимости на общем приложении пережила бы тест и досталась
    # соседу — такой тест должен собирать своё приложение.
    assert not shared_app.dependency_overrides, "dependency_overrides на общем приложении"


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
def model_stub():
    """Заглушка модели, различающая роли. Быстрый набор не ходит в сеть.

    Роль обязательно различается: `solver` возвращает эталонный ответ задачи, а
    `dialog` — подсказку. Общая на все роли заглушка делала эталоном текст
    подсказки, после чего страж честно признавал подсказку утечкой ответа и
    заменял её — тест падал по причине, к своему предмету не относящейся.
    """
    from app.llm import Reply

    def factory(hint: str = "Что известно в задаче?", answer: str | None = "15"):
        def fake_ask(conn, role, messages, **kwargs):
            if role == "solver":
                return Reply(answer or "неизвестно", "gemma4:12b", 5, 5, 0.0)
            return Reply(hint, "gemma4:12b", 10, 20, 0.0)

        return fake_ask

    return factory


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
