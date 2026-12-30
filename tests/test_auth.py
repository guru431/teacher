from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.accounts import authenticate, create_account, hash_password, verify_password
from app.db import connect, migrate
from app.profile.store import add_child
from tests.conftest import api_routes

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "t.db")
    migrate(connection, MIGRATIONS)
    return connection


def test_production_scrypt_parameters_are_strong():
    """Тесты считают дешёвый хэш; боевое значение сторожит этот тест.

    Читается из файла, а не из модуля: в прогоне константа подменена фикстурой,
    и проверка по модулю была бы проверкой самой себя.
    """
    import re

    source = (Path(__file__).resolve().parent.parent / "app" / "accounts.py").read_text(
        encoding="utf-8"
    )
    n = int(re.search(r"^SCRYPT_N = 2\*\*(\d+)", source, re.M).group(1))

    assert n >= 14, "ослаблен боевой scrypt — проверка пароля стала дешёвой для перебора"


def test_password_hash_is_salted_and_verifiable():
    first = hash_password("одинаковый")
    second = hash_password("одинаковый")

    assert first != second, "соль не применяется — одинаковые пароли дают одинаковый хэш"
    assert verify_password("одинаковый", first)
    assert not verify_password("другой", first)


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "не-хэш-вовсе",
        "scrypt$16384$8$1$не-base64$тоже-не-base64",
        "scrypt$много$8$1$c2FsdA==$ZGlnZXN0",
        "scrypt$3$8$1$c2FsdA==$ZGlnZXN0",
    ],
)
def test_broken_password_hash_denies_entry_instead_of_crashing(stored):
    """Испорченная строка в БД — это отказ во входе, а не 500 на каждой попытке."""
    assert verify_password("любой", stored) is False


def test_password_is_not_stored_in_plaintext(conn):
    create_account(conn, "mama", "секрет-родителя", role="parent", child_id=None, now=NOW)

    stored = conn.execute("SELECT password_hash FROM account").fetchone()["password_hash"]

    assert "секрет-родителя" not in stored


def test_authenticate_accepts_right_password_and_rejects_wrong(conn):
    create_account(conn, "mama", "секрет-родителя", role="parent", child_id=None, now=NOW)

    assert authenticate(conn, "mama", "секрет-родителя")["role"] == "parent"
    assert authenticate(conn, "mama", "не тот") is None
    assert authenticate(conn, "нет-такого", "секрет-родителя") is None


def test_login_is_case_insensitive_and_unique(conn):
    import sqlite3

    create_account(conn, "mama", "секрет-родителя", role="parent", child_id=None, now=NOW)

    assert authenticate(conn, "MAMA", "секрет-родителя") is not None
    with pytest.raises(sqlite3.IntegrityError):
        create_account(conn, "Mama", "другой пароль", role="parent", child_id=None, now=NOW)


def test_cyrillic_login_is_case_insensitive_too(conn):
    """`COLLATE NOCASE` складывает 26 латинских букв и ничего больше.

    Семья русскоязычная: завести «Маша» ничто не мешает, а первоклассник с Caps
    Lock на планшете получал отказ, неотличимый от неверного пароля. Регистр
    складывает Python до запроса — иначе «Маша» и «маша» были бы двумя записями
    для базы и одним ключом для счётчика перебора.
    """
    import sqlite3

    create_account(conn, "Маша", "пароль-маши", role="parent", child_id=None, now=NOW)

    assert authenticate(conn, "маша", "пароль-маши") is not None
    assert authenticate(conn, "МАША", "пароль-маши") is not None
    with pytest.raises(sqlite3.IntegrityError):
        create_account(conn, "МАША", "другой пароль", role="parent", child_id=None, now=NOW)


def test_child_account_requires_child_id(conn):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        create_account(conn, "syn", "пароль-сына", role="child", child_id=None, now=NOW)


def test_child_gets_a_login_together_with_the_child(conn):
    """Ученик и вход заводятся одной операцией — отдельного шага больше нет."""
    child_id = add_child(conn, "Старший", grade=5, login="syn", password="пароль-сына", now=NOW)

    assert authenticate(conn, "syn", "пароль-сына")["child_id"] == child_id


def test_a_failed_login_leaves_no_half_written_child(conn):
    """Целиком или никак: занятый логин не должен оставлять ученика без входа."""
    import sqlite3

    add_child(conn, "Старший", grade=5, login="syn", password="пароль-сына", now=NOW)

    with pytest.raises(sqlite3.IntegrityError):
        add_child(conn, "Младший", grade=1, login="syn", password="другой-пароль", now=NOW)

    assert [row["name"] for row in conn.execute("SELECT name FROM child")] == ["Старший"]


def test_all_routes_require_login(shared_app):
    """Ни одного анонимного экрана: сервис доступен из интернета."""
    from app.web.auth import current_account, require_parent

    # /ready анонимен намеренно: его опрашивает монитор, а отдаёт он только
    # названия неисправных контуров («database», «files») — ни путей, ни данных.
    public = {"/login", "/logout", "/health", "/ready"}
    routes = [
        route
        for route in api_routes(shared_app.routes)
        if route.path not in public
    ]
    assert routes, "роуты не найдены — тест бессмысленен"

    for route in routes:
        guards = {dependency.call for dependency in route.dependant.dependencies}
        assert guards & {current_account, require_parent}, f"{route.path} открыт анонимно"


def test_parent_routes_require_parent_role(client, parent_login, child_login):
    child_login()
    assert client.get("/parent/").status_code == 403

    parent_login()
    assert client.get("/parent/").status_code == 200


def test_child_cannot_open_another_childs_card(client, child_login):
    """Ребёнок видит свой контур и только его."""
    child_login()

    assert client.get("/child/1").status_code == 200
    assert client.get("/child/2").status_code == 404


def test_login_page_is_anonymous_and_has_form(client):
    page = client.get("/login")

    assert page.status_code == 200
    assert 'name="login"' in page.text
    assert 'name="password"' in page.text


def test_login_locks_after_five_failures(client):
    for _ in range(5):
        client.post("/login", data={"login": "mama", "password": "не тот"})

    blocked = client.post("/login", data={"login": "mama", "password": "секрет-родителя"})

    assert blocked.status_code == 429, "перебор пароля ничем не ограничен"


def test_password_change_invalidates_old_session(client, parent_login, conn_factory):
    from app.accounts import set_password

    parent_login()
    assert client.get("/parent/").status_code == 200

    with conn_factory() as conn:
        set_password(conn, 1, "новый пароль")

    assert client.get("/parent/").status_code == 403


def test_parent_session_expires_after_its_ttl(client, parent_login, monkeypatch):
    """Срок родительской сессии проверяется инъекцией времени, а не ожиданием.

    Ради этого `auth` читает часы через `app.clock.epoch`, а не `time.time()`:
    иначе двенадцатичасовой срок можно проверить только двенадцатью часами.
    """
    from app.clock import epoch
    from app.web import auth

    parent_login()
    assert client.get("/parent/").status_code == 200

    later = epoch() + auth.PARENT_TTL + 1
    monkeypatch.setattr(auth, "epoch", lambda: later)

    assert client.get("/parent/").status_code == 403


def test_child_session_lives_longer_than_the_parent_one(client, child_login, monkeypatch):
    """Оба срока считает `app.clock`, а не часы itsdangerous.

    Иначе 180-дневный детский срок проверяется только календарём, а у одного
    понятия оказывается два источника времени.
    """
    from app.clock import epoch
    from app.web import auth

    child_login()
    started = epoch()

    monkeypatch.setattr(auth, "epoch", lambda: started + auth.PARENT_TTL + 1)
    assert client.get("/child/1").status_code == 200, "ребёнку выдан родительский срок"

    monkeypatch.setattr(auth, "epoch", lambda: started + auth.CHILD_TTL + 1)
    assert client.get("/child/1").status_code == 403


def test_invalid_session_sends_a_browser_to_the_login_form(client, parent_login, monkeypatch):
    """403 с кнопкой на `/`, который отвечает тем же 403, — это тупик.

    С планшета в режиме приложения `/` и есть первый экран: ребёнок, которому
    сменили пароль, видел ошибку и кнопку, ведущую на ту же ошибку.
    """
    from app.clock import epoch
    from app.web import auth

    parent_login()
    monkeypatch.setattr(auth, "epoch", lambda: epoch() + auth.PARENT_TTL + 1)

    page = client.get("/", headers={"accept": "text/html"}, follow_redirects=False)

    assert page.status_code == 303
    assert page.headers["location"] == "/login"
    assert "Max-Age=0" in page.headers["set-cookie"], "недействительная cookie осталась в браузере"


def test_invalid_session_still_answers_403_to_a_monitor(client):
    """Монитору и curl нужен код, а не переход на страницу входа."""
    assert client.get("/").status_code == 403


def test_wrong_password_returns_the_form_with_a_message(client, accounts):
    """Опечатка — не повод показывать экран ошибки с пустым полем логина."""
    answer = client.post("/login", data={"login": "mama", "password": "не тот"})

    assert answer.status_code == 403
    assert "Неверный логин или пароль." in answer.text
    assert 'name="password"' in answer.text, "форма исчезла — вводить заново негде"
    assert 'value="mama"' in answer.text, "логин очищен, набирать заново"


def test_parent_stays_signed_in_after_changing_own_password(client, parent_login):
    """Смена пароля обрывает сессии записи — включая ту, из которой её сменили."""
    parent_login()

    changed = client.post(
        "/parent/accounts/password",
        data={"account_id": "1", "password": "новый пароль", "current_password": "секрет-родителя"},
    )

    assert changed.status_code == 200
    assert client.get("/parent/children").status_code == 200, "родителя выбросило со своего же экрана"


def test_changing_someone_elses_password_ends_their_session(client, parent_login, child_login):
    """А вот чужую сессию смена пароля обязана оборвать — это и есть отзыв доступа."""
    child_login()
    child = client.cookies.get("teacher_session")

    parent_login()
    client.post("/parent/accounts/password",
                data={"account_id": "2", "password": "новый пароль", "current_password": "секрет-родителя"})

    client.cookies.clear()
    client.cookies.set("teacher_session", child)
    assert client.get("/child/1").status_code == 403


def test_ending_all_sessions_revokes_a_copied_cookie(client, parent_login, child_login):
    """Отзыв доступа без нового пароля: детская сессия живёт полгода.

    «Выйти» удаляет cookie только в том браузере, где нажато, — скопированная
    остаётся действующей до конца срока, а сменить пароль значит заставить
    семилетку выучить новый.
    """
    child_login()
    stolen = client.cookies.get("teacher_session")

    parent_login()
    client.post("/parent/accounts/end-sessions", data={"account_id": "2"})

    client.cookies.clear()
    client.cookies.set("teacher_session", stolen)
    assert client.get("/child/1").status_code == 403


def test_ending_own_sessions_keeps_the_current_one(client, parent_login):
    """Свой вход завершают, когда потерян телефон, — не выходя при этом сами."""
    parent_login()

    ended = client.post("/parent/accounts/end-sessions", data={"account_id": "1"})

    assert ended.status_code == 200
    assert client.get("/parent/children").status_code == 200


def test_form_from_a_foreign_page_is_rejected(client, parent_login):
    parent_login()
    form = {"name": "Чужой", "grade": "5", "login": "chuzhoy", "password": "пароль"}

    from_outside = client.post(
        "/parent/children", data=form, headers={"origin": "https://evil.example"}
    )
    by_fetch_metadata = client.post(
        "/parent/children", data=form, headers={"sec-fetch-site": "cross-site"}
    )

    assert from_outside.status_code == 403
    assert by_fetch_metadata.status_code == 403


@pytest.mark.parametrize("origin", [None, "http://testserver"])
def test_same_site_fetch_metadata_cannot_change_state(client, parent_login, origin):
    parent_login()
    headers = {"sec-fetch-site": "same-site"}
    if origin is not None:
        headers["origin"] = origin
    result = client.post("/parent/children", headers=headers,
                         data={"name": "Ученик", "grade": 5, "login": "new", "password": "пароль"})
    assert result.status_code == 403


def test_throttle_caps_keys_and_commits_only_an_admitted_attempt():
    from app.web.auth import Throttle

    address = Throttle(1, 60, max_keys=3, monotonic=lambda: 0)
    global_limit = Throttle(1, 60, max_keys=1, monotonic=lambda: 0)
    assert global_limit.take("all")
    assert not Throttle.take_together((global_limit, "all"), (address, "new"))
    assert not address._buckets
    for key in ["one", "two", "three", "four"]:
        assert address.take(key)
    assert list(address._buckets) == ["two", "three", "four"]
    global_limit.reset("all")
    assert not Throttle.take_together((global_limit, "all"), (address, "four"))
    assert global_limit.take("all")


def test_forwarded_address_uses_last_header_and_groups_ipv6():
    from starlette.requests import Request

    from app.web.auth import client_address

    request = Request({"type": "http", "headers": [
        (b"x-forwarded-for", b"203.0.113.1"),
        (b"x-forwarded-for", b"198.51.100.1, 2001:db8:0:1::123"),
    ]})
    assert client_address(request) == "2001:db8:0:1::/64"


def test_critical_parent_actions_require_the_current_password(client, parent_login):
    parent_login()
    for path, data in [
        ("/parent/accounts", {"role": "parent", "login": "adults", "password": "новый пароль"}),
        ("/parent/accounts/password", {"account_id": 1, "password": "новый пароль"}),
        ("/parent/delete/account/2", {}),
        ("/parent/delete/child/1", {}),
    ]:
        assert client.post(path, data=data).status_code == 400
    assert client.post("/parent/accounts/password", data={
        "account_id": 1, "password": "новый пароль", "current_password": "не тот пароль",
    }).status_code == 403
    assert parent_login().status_code == 200


def test_form_from_our_own_page_still_works(client, parent_login):
    """Проверка не должна ломать обычную отправку формы из браузера."""
    parent_login()

    added = client.post(
        "/parent/children",
        data={"name": "Свой", "grade": "5", "login": "svoy", "password": "пароль"},
        headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"},
        follow_redirects=False,
    )

    assert added.status_code == 303


@pytest.mark.parametrize(("origin", "status"), [
    ("https://testserver", 303),
    ("http://testserver", 403),
    ("https://testserver:444", 403),
])
def test_origin_fallback_checks_the_scheme_and_port(client, accounts, origin, status):
    entered = client.post(
        "https://testserver:443/login",
        data={"login": "mama", "password": "секрет-родителя"},
        headers={"origin": origin},
        follow_redirects=False,
    )

    assert entered.status_code == status


def test_firefox_sends_null_origin_and_must_still_be_let_in(client, accounts):
    """Firefox при `Referrer-Policy: no-referrer` шлёт `Origin: null` со СВОЕЙ страницы.

    Политику ставим мы сами — и в приложении, и в vhost. Chrome и Safari
    отправляют полный Origin независимо от неё, а Firefox распространяет её и
    на Origin формы. Проверка сравнивала `null` с хостом, не находила
    совпадения и объявляла собственную форму входа чужой страницей: в журнале
    Apache 403 у каждого POST /teacher/login из Firefox 154, при живом сервисе
    и верном пароле (06.09.2026).

    `Sec-Fetch-Site` тот же запрос помечает как `same-origin`, и это надёжнее
    Origin: подделать заголовок `Sec-*` со страницы нельзя, он для того и
    придуман.
    """
    entered = client.post(
        "/login",
        data={"login": "mama", "password": "секрет-родителя"},
        headers={"origin": "null", "sec-fetch-site": "same-origin"},
        follow_redirects=False,
    )

    assert entered.status_code == 303


def test_null_origin_without_fetch_metadata_is_still_refused(client, parent_login):
    """Без `Sec-Fetch-Site` доверять нечему: `null` — это песочница или file://."""
    parent_login()

    from_nowhere = client.post(
        "/parent/children", data={"name": "Чужой", "grade": "5"}, headers={"origin": "null"}
    )

    assert from_nowhere.status_code == 403


def test_session_cookie_flags_in_production_mode(tmp_path, monkeypatch):
    """У установки от корня домена cookie с флагом Secure и путём /."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("TEACHER_DB_PATH", str(tmp_path / "teacher.db"))
    monkeypatch.setenv("TEACHER_FILES_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("TEACHER_SESSION_SECRET", "test-secret")
    monkeypatch.setenv("TEACHER_BASE_PATH", "")
    monkeypatch.setenv("TEACHER_SECURE_COOKIES", "1")

    from app.accounts import create_account
    from app.config import get_settings
    from app.db import connect
    from app.main import create_app

    get_settings.cache_clear()
    app = create_app()
    with connect(get_settings().db_path) as setup:
        create_account(setup, "mama", "секрет-родителя", role="parent", child_id=None, now=NOW)

    # follow_redirects=False: после входа отдаётся 303, и по редиректу клиент
    # уехал бы на страницу, в заголовках которой set-cookie уже нет.
    cookie = TestClient(app, base_url="https://teacher.example.com").post(
        "/login",
        data={"login": "mama", "password": "секрет-родителя"},
        follow_redirects=False,
    ).headers["set-cookie"]

    assert "Path=/;" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    get_settings.cache_clear()
