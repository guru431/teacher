import hashlib
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.accounts import authenticate
from app.clock import epoch
from app.config import get_settings
from app.validation import LOGIN_MAX, PASSWORD_MAX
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
# Общий потолок на все логины сразу: счёт по логину не мешал перебирать с
# новым логином на каждом запросе, а каждый запрос — это scrypt.
GLOBAL_CAPACITY = 60
GLOBAL_REFILL_SECONDS = 0.5
# Одновременно считаются два scrypt: у хоста свободно около гигабайта, а
# каждая проверка держит 32 МБ и ядро. Остальные ждут очереди, и если очередь
# не двинулась за секунду — 429, а не растущий пул запросов.
CONCURRENT_CHECKS = 2
CHECK_WAIT_SECONDS = 1.0
# Тело формы входа: два поля с ограниченной длиной. Apache пускает в /teacher/
# до 12 МиБ, и без этой проверки любой запрос к /login мог занять память.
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
        self._buckets: dict[str, tuple[float, float]] = {}

    def take(self, key: str) -> bool:
        with self._lock:
            now = self._monotonic()
            tokens, updated = self._buckets.get(key, (float(self.capacity), now))
            tokens = min(self.capacity, tokens + (now - updated) / self.refill_seconds)
            if tokens < 1:
                self._buckets[key] = (tokens, now)
                return False
            self._buckets[key] = (tokens - 1, now)
            self._forget_recovered(now)
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()

    def _forget_recovered(self, now: float) -> None:
        """Полностью дозаправленное ведро неотличимо от отсутствующего."""
        if len(self._buckets) <= self.max_keys:
            return
        self._buckets = {
            key: state
            for key, state in self._buckets.items()
            if min(self.capacity, state[0] + (now - state[1]) / self.refill_seconds)
            < self.capacity
        }


# Тормоз на перебор — по логину, а не по IP: сервис за прокси и слушает
# unix-сокет, X-Forwarded-For управляется клиентом.
_LOGIN_THROTTLE = Throttle(MAX_FAILS, LOGIN_REFILL_SECONDS)
_GLOBAL_THROTTLE = Throttle(GLOBAL_CAPACITY, GLOBAL_REFILL_SECONDS, max_keys=1)
_CHECK_SLOTS = threading.BoundedSemaphore(CONCURRENT_CHECKS)

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt="session")


def _cookie_path() -> str:
    return get_settings().base_path + "/"


def _password_fingerprint(password_hash: str) -> str:
    """Отпечаток пароля, кладётся в сессию, чтобы смена пароля её обрывала.

    Именно отпечаток, а не срез самого хэша: первые символы у всех записей
    одинаковы («scrypt$16384$…»), и сравнение по ним всегда истинно — сессия
    переживала бы смену пароля. Сам хэш в cookie не кладём: cookie подписана,
    но не зашифрована, и её содержимое читает любой, у кого она есть.
    """
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


def current_account(request: Request, conn=Depends(get_conn)) -> dict:
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        raise HTTPException(status_code=403, detail="Сюда нужно войти под своим логином.")
    try:
        payload = _serializer().loads(raw, max_age=CHILD_TTL)
    except (BadSignature, SignatureExpired):
        raise HTTPException(status_code=403, detail="Вход больше не действует — войдите заново.") from None

    row = conn.execute(
        "SELECT * FROM account WHERE id = ?", (payload.get("id"),)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=403, detail="Этой учётной записи больше нет.")
    # Смена пароля обрывает все прежние сессии этой учётной записи.
    if payload.get("pw") != _password_fingerprint(row["password_hash"]):
        raise HTTPException(status_code=403, detail="Пароль изменился — войдите заново.")
    if row["role"] == "parent" and epoch() - payload.get("at", 0) > PARENT_TTL:
        raise HTTPException(status_code=403, detail="Вход больше не действует — войдите заново.")
    return dict(row)


def require_parent(account: dict = Depends(current_account)) -> dict:
    if account["role"] != "parent":
        raise HTTPException(status_code=403, detail="Этот раздел открыт только родителю.")
    return account


@router.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", template_globals())


@router.post("/login")
def login(
    login: str = Form(...),
    password: str = Form(...),
    conn=Depends(get_conn),
) -> RedirectResponse:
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

    key = login.strip().casefold()
    if not _LOGIN_THROTTLE.take(key) or not _GLOBAL_THROTTLE.take("all"):
        log.warning("login throttled: 429 (ключ длиной %d знаков)", len(key))
        raise HTTPException(status_code=429, detail="Слишком много попыток. Подождите минуту.")

    # Семафор, а не только счётчик: жетоны ограничивают частоту, но не
    # одновременность, а дорого именно одновременное хэширование.
    if not _CHECK_SLOTS.acquire(timeout=CHECK_WAIT_SECONDS):
        log.warning("login throttled: 429 (очередь проверок переполнена)")
        raise HTTPException(status_code=429, detail="Слишком много попыток. Подождите минуту.")
    try:
        account = authenticate(conn, login, password)
    finally:
        _CHECK_SLOTS.release()

    if account is None:
        raise HTTPException(status_code=403, detail="Неверный логин или пароль.")

    _LOGIN_THROTTLE.reset(key)
    settings = get_settings()
    # Ребёнка на его карточку уводит уже корневой экран — здесь развилки нет.
    response = RedirectResponse(settings.base_path + "/", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        _serializer().dumps(
            {
                "id": account["id"],
                "pw": _password_fingerprint(account["password_hash"]),
                "at": int(epoch()),
            }
        ),
        path=_cookie_path(),
        max_age=PARENT_TTL if account["role"] == "parent" else CHILD_TTL,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
    )
    return response


@router.post("/logout")
def logout() -> RedirectResponse:
    response = RedirectResponse(get_settings().base_path + "/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path=_cookie_path())
    return response
