import hashlib
import ipaddress
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer

from app.accounts import authenticate, verify_password
from app.clock import epoch
from app.config import get_settings
from app.validation import LOGIN_MAX, PASSWORD_MAX, normalise_login
from app.web.deps import get_conn, template_globals

log = logging.getLogger("teacher.auth")

COOKIE_NAME = "teacher_session"
PARENT_TTL = 12 * 3600
# 180 дней: семилетка не должен вводить пароль ежедневно — иначе пароль
# оказывается записан на бумажке рядом с планшетом. Отзывается сменой пароля.
CHILD_TTL = 180 * 24 * 3600

MAX_FAILS = 5
# Один жетон в минуту после исчерпания пятёрки. Прежняя блокировка «пять
# попыток — и пять минут молчания» позволяла постороннему выключить вход всей
# семье: достаточно пять раз подряд ошибиться под известным логином. Ведро с
# дозаправкой сохраняет тормоз для перебора, но семья ждёт минуту, а не сеанс.
LOGIN_REFILL_SECONDS = 60
# Ведро на адрес. Ёмкость больше, чем на логин: за домашним адресом сидит вся
# семья, и её попытки складываются. При исчерпании адресного ведра общее
# сохраняет жетоны для других адресов.
ADDRESS_CAPACITY = 20
ADDRESS_REFILL_SECONDS = 30
# Общий потолок на все логины сразу: счёт по логину не мешал перебирать с
# новым логином на каждом запросе, а каждый запрос — это scrypt.
GLOBAL_CAPACITY = 60
GLOBAL_REFILL_SECONDS = 0.5
# Одновременно считаются два scrypt: у хоста свободно около гигабайта, а
# каждая проверка держит 32 МБ и ядро. Остальные ждут очереди, и если очередь
# не двинулась за секунду — 429, а не растущий пул запросов.
CONCURRENT_CHECKS = 2
CHECK_WAIT_SECONDS = 1.0
# Тело формы входа: два поля с ограниченной длиной. Apache пускает в сервис
# до 12 МиБ, и без этой проверки любой запрос к /login мог занять память.
# Проверяет middleware `limit_login_body` в app/main.py — до разбора формы.
MAX_LOGIN_BODY = 4096


class Throttle:
    """Ведро с жетонами на ключ: capacity попыток сразу, дальше по одной раз в refill.

    Жетон берётся ДО проверки пароля, а не после неудачи. Прежний счётчик
    увеличивался после `authenticate()`, поэтому сто одновременных запросов
    все проходили проверку блокировки раньше, чем хоть один досчитал до пяти.

    Словарь ограничен: ключом служит присланный логин, и перебор с новым
    логином на каждом запросе выращивал его без предела.
    """

    def __init__(
        self,
        capacity: int,
        refill_seconds: float,
        *,
        max_keys: int = 2048,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.capacity = capacity
        self.refill_seconds = refill_seconds
        self.max_keys = max_keys
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    @staticmethod
    def take_together(*keys: tuple["Throttle", str]) -> bool:
        # Все вызывающие обходят вёдра в одном порядке. Проверяем остатки
        # под теми же блокировками, что держат последующее списание.
        with ExitStack() as locks:
            updates = []
            for bucket, key in keys:
                locks.enter_context(bucket._lock)
                now = bucket._monotonic()
                tokens, updated = bucket._buckets.get(key, (float(bucket.capacity), now))
                tokens = min(bucket.capacity, tokens + (now - updated) / bucket.refill_seconds)
                if tokens < 1:
                    return False
                updates.append((bucket, key, tokens - 1, now))
            for bucket, key, tokens, now in updates:
                bucket._buckets[key] = (tokens, now)
                bucket._buckets.move_to_end(key)
                if len(bucket._buckets) > bucket.max_keys:
                    bucket._buckets.popitem(last=False)
            return True

    def take(self, key: str) -> bool:
        return self.take_together((self, key))

    def reset(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()

_LOGIN_THROTTLE = Throttle(MAX_FAILS, LOGIN_REFILL_SECONDS)
_ADDRESS_THROTTLE = Throttle(ADDRESS_CAPACITY, ADDRESS_REFILL_SECONDS)
_GLOBAL_THROTTLE = Throttle(GLOBAL_CAPACITY, GLOBAL_REFILL_SECONDS, max_keys=1)
_CHECK_SLOTS = threading.BoundedSemaphore(CONCURRENT_CHECKS)

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()


class SessionInvalid(Exception):
    """Войти нужно заново: cookie нет, она не действует или запись изменилась.

    Не то же самое, что «этот раздел открыт только родителю»: там сессия
    исправна и человеку некуда идти по ссылке «войти». Здесь же 403 заводил в
    тупик — страница ошибки предлагала «Вернуться в учебную», то есть на `/`, а
    тот отвечал тем же 403. С планшета в режиме приложения (`start_url` —
    корень сервиса) это первый экран: ребёнок, которому родитель сменил пароль,
    видел ошибку и кнопку, ведущую на ту же ошибку.
    """


def client_address(request: Request) -> str | None:
    """Адрес клиента — ПОСЛЕДНИЙ элемент `X-Forwarded-For`, а не первый.

    До сокета доходит только Apache, а `mod_proxy_http` дописывает реальный
    адрес соединения в конец заголовка. Первым элементам верить нельзя — их
    прислал клиент; последнему можно, его поставил наш собственный прокси.
    `request.client` не годится: uvicorn запущен с `forwarded_allow_ips="*"` и
    подставляет туда как раз первый, клиентский элемент.

    None — адреса нет вовсе (у клиента unix-сокета его и не бывает, а заголовок
    прокси может не добавить). Тогда ведро по адресу пропускается: одно общее
    ведро «неизвестный» на всю семью — это ровно тот тормоз, от которого адресное
    ведро и должно избавлять.
    """
    forwarded = request.headers.getlist("x-forwarded-for")
    if forwarded:
        address = forwarded[-1].rsplit(",", 1)[-1].strip() or None
    else:
        address = request.client.host if request.client is not None else None
    if address is not None and ":" in address:
        try:
            ipv6 = ipaddress.IPv6Address(address)
        except ValueError:
            return address
        if ipv6.ipv4_mapped is not None:
            return str(ipv6.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(ipv6), 64), strict=False))
    return address


def _limited_password_check(request: Request, key: str, check: Callable):
    address = client_address(request)
    keys = [(_GLOBAL_THROTTLE, "all"), (_LOGIN_THROTTLE, key)]
    if address is not None:
        keys.append((_ADDRESS_THROTTLE, address))
    message = "Слишком много попыток. Подождите минуту."
    if not Throttle.take_together(*keys):
        log.warning("password check throttled: 429")
        raise HTTPException(status_code=429, detail=message)
    if not _CHECK_SLOTS.acquire(timeout=CHECK_WAIT_SECONDS):
        log.warning("password check throttled: 429 (очередь проверок переполнена)")
        raise HTTPException(status_code=429, detail=message)
    try:
        result = check()
    finally:
        _CHECK_SLOTS.release()
    if result:
        _LOGIN_THROTTLE.reset(key)
    return result


def confirm_parent_password(request: Request, account: dict, password: str) -> None:
    if not password or len(password) > PASSWORD_MAX:
        raise HTTPException(status_code=400, detail="Введите текущий пароль родителя.")
    if not _limited_password_check(
        request, normalise_login(account["login"]),
        lambda: verify_password(password, account["password_hash"]),
    ):
        raise HTTPException(status_code=403, detail="Текущий пароль родителя неверен.")


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt="session")


def cookie_path() -> str:
    return get_settings().base_path + "/"


def _password_fingerprint(password_hash: str) -> str:
    """Отпечаток пароля, кладётся в сессию, чтобы смена пароля её обрывала.

    Именно отпечаток, а не срез самого хэша: первые символы у всех записей
    одинаковы («scrypt$16384$…»), и сравнение по ним всегда истинно — сессия
    переживала бы смену пароля. Сам хэш в cookie не кладём: cookie подписана,
    но не зашифрована, и её содержимое читает любой, у кого она есть.
    """
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def session_ttl(role: str) -> int:
    return PARENT_TTL if role == "parent" else CHILD_TTL


def current_account(request: Request, conn=Depends(get_conn)) -> dict:
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        raise SessionInvalid("Сюда нужно войти под своим логином.")
    try:
        # Без `max_age`: срок считает `epoch()` ниже — по роли и по одним часам
        # с остальным сервисом. itsdangerous читает системные часы сам, внутри
        # библиотеки, и 180-дневный детский срок нельзя было бы проверить ничем,
        # кроме календаря: правило «часы читает только clock.py» обходилось не
        # строкой в app/, а зависимостью.
        payload = _serializer().loads(raw)
    except BadSignature:
        raise SessionInvalid("Вход больше не действует — войдите заново.") from None

    row = conn.execute(
        "SELECT * FROM account WHERE id = ?", (payload.get("id"),)
    ).fetchone()
    if row is None:
        raise SessionInvalid("Этой учётной записи больше нет.")
    # Смена пароля обрывает все прежние сессии этой учётной записи.
    if payload.get("pw") != _password_fingerprint(row["password_hash"]):
        raise SessionInvalid("Пароль изменился — войдите заново.")
    # А это — «выйти на всех устройствах»: то же самое, но без нового пароля.
    # Умолчание 0, а не None: после миграции у всех записей счётчик нулевой, и
    # без умолчания первая же выкладка выгнала бы всю семью — включая ребёнка,
    # у которого вход был запомнен на полгода.
    if payload.get("sv", 0) != row["session_version"]:
        raise SessionInvalid("Входы завершены на всех устройствах — войдите заново.")
    if epoch() - payload.get("at", 0) > session_ttl(row["role"]):
        raise SessionInvalid("Вход больше не действует — войдите заново.")
    request.state.account_view = dict(row)
    return dict(row)


def require_parent(account: dict = Depends(current_account)) -> dict:
    if account["role"] != "parent":
        raise HTTPException(status_code=403, detail="Этот раздел открыт только родителю.")
    return account


def issue_session(response: Response, account: dict | sqlite3.Row) -> Response:
    """Положить в ответ cookie сессии этой учётной записи.

    Одно место на вход и на смену собственного пароля: смена обрывает все
    сессии записи, включая ту, из которой её и сменили, и без переиздания
    родитель отправлялся на форму входа сразу после нажатия «сменить пароль».
    """
    settings = get_settings()
    response.set_cookie(
        COOKIE_NAME,
        _serializer().dumps(
            {
                "id": account["id"],
                "pw": _password_fingerprint(account["password_hash"]),
                "sv": account["session_version"],
                "at": int(epoch()),
            }
        ),
        path=cookie_path(),
        max_age=session_ttl(account["role"]),
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
    )
    return response


def _login_screen(request: Request, *, error: str | None = None, login: str = "", status_code: int = 200):
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": error, "login_value": login, **template_globals()},
        status_code=status_code,
    )


@router.get("/login")
def login_page(request: Request):
    return _login_screen(request)


@router.post("/login")
def login(
    request: Request,
    login: str = Form(...),
    password: str = Form(...),
    conn=Depends(get_conn),
):
    """Вход из браузера, поэтому ответ — переход на экран, а не JSON.

    Форму отправляет обычный браузер: тело ответа он покажет как есть, и
    пользователь после верного пароля видел «{"role": "parent"}» вместо
    приложения. Код 303 переводит переход в GET — повторное обновление
    страницы не отправляет пароль заново.
    """
    # Длина проверяется до всего остального: scrypt считает от строки любой
    # длины, и мегабайтный «пароль» стоил бы ровно столько же CPU, сколько
    # настоящий, только ещё и памяти.
    if len(login) > LOGIN_MAX or len(password) > PASSWORD_MAX:
        raise HTTPException(status_code=400, detail="Логин или пароль неправдоподобно длинный.")

    # Ключ тот же, каким логин лежит в базе: иначе «Маша» и «маша» — один ключ
    # для счётчика и две записи для базы, и пять ошибок под одним написанием
    # выключали вход другому.
    key = normalise_login(login)
    account = _limited_password_check(request, key, lambda: authenticate(conn, login, password))

    if account is None:
        # Та же форма с сообщением, а не отдельная страница 403: иначе
        # опечатавшийся первоклассник получает экран ошибки, кнопку «назад» и
        # пустое поле логина вместо одной подсказки над формой.
        return _login_screen(
            request, error="Неверный логин или пароль.", login=login, status_code=403
        )

    # Ребёнка на его карточку уводит уже корневой экран — здесь развилки нет.
    return issue_session(
        RedirectResponse(get_settings().base_path + "/", status_code=303), account
    )


@router.post("/logout")
def logout() -> RedirectResponse:
    response = RedirectResponse(get_settings().base_path + "/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path=cookie_path())
    return response
