import hashlib
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.accounts import authenticate
from app.config import get_settings
from app.web.deps import get_conn

COOKIE_NAME = "teacher_session"
PARENT_TTL = 12 * 3600
# 180 дней: семилетка не должен вводить пароль ежедневно — иначе пароль
# оказывается записан на бумажке рядом с планшетом. Отзывается сменой пароля.
CHILD_TTL = 180 * 24 * 3600

# Тормоз на перебор — по логину, а не по IP: сервис за прокси и слушает
# unix-сокет, X-Forwarded-For управляется клиентом.
_FAILS: dict[str, int] = {}
_BLOCKED_UNTIL: dict[str, float] = {}
MAX_FAILS = 5
BLOCK_SECONDS = 300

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
        raise HTTPException(status_code=403, detail="нужен вход")
    try:
        payload = _serializer().loads(raw, max_age=CHILD_TTL)
    except (BadSignature, SignatureExpired):
        raise HTTPException(status_code=403, detail="сессия истекла") from None

    row = conn.execute(
        "SELECT * FROM account WHERE id = ?", (payload.get("id"),)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=403, detail="учётная запись удалена")
    # Смена пароля обрывает все прежние сессии этой учётной записи.
    if payload.get("pw") != _password_fingerprint(row["password_hash"]):
        raise HTTPException(status_code=403, detail="пароль изменён, нужен вход")
    if row["role"] == "parent" and time.time() - payload.get("at", 0) > PARENT_TTL:
        raise HTTPException(status_code=403, detail="сессия истекла")
    return dict(row)


def require_parent(account: dict = Depends(current_account)) -> dict:
    if account["role"] != "parent":
        raise HTTPException(status_code=403, detail="только для родителя")
    return account


@router.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(
        request, "login.html", {"base": get_settings().base_path}
    )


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
    key = login.strip().lower()
    if time.monotonic() < _BLOCKED_UNTIL.get(key, 0):
        raise HTTPException(status_code=429, detail="слишком много попыток")

    account = authenticate(conn, login, password)
    if account is None:
        _FAILS[key] = _FAILS.get(key, 0) + 1
        if _FAILS[key] >= MAX_FAILS:
            _BLOCKED_UNTIL[key] = time.monotonic() + BLOCK_SECONDS
            _FAILS[key] = 0
        raise HTTPException(status_code=403, detail="неверный логин или пароль")

    _FAILS.pop(key, None)
    settings = get_settings()
    # Ребёнка на его карточку уводит уже корневой экран — здесь развилки нет.
    response = RedirectResponse(settings.base_path + "/", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        _serializer().dumps(
            {
                "id": account["id"],
                "pw": _password_fingerprint(account["password_hash"]),
                "at": int(time.time()),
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
