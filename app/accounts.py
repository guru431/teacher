"""Учётные записи. Пароли — scrypt из стандартной библиотеки.

Отдельной зависимости (bcrypt, passlib) проект не заводит: scrypt есть в
stdlib и является полноценным KDF. Параметры подобраны так, чтобы проверка
занимала около 100 мс — незаметно для семьи, дорого для перебора.
"""

import base64
import hashlib
import secrets
import sqlite3
import sys
from datetime import datetime

from app.errors import Invalid, NotFound, translate_integrity_error
from app.validation import (
    CHILD_PASSWORD_MIN,
    PARENT_PASSWORD_MIN,
    clean_login,
    clean_password,
    normalise_login,
)

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
ROLES = frozenset({"parent", "child"})


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P
    )
    return "scrypt${}${}${}${}${}".format(
        SCRYPT_N,
        SCRYPT_R,
        SCRYPT_P,
        base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    """Испорченная запись — это отказ во входе, а не 500 на каждой попытке.

    Разбор целиком в try: не только `split` умеет падать. Нечисловые параметры
    даёт `int()`, обрезанную соль — `base64.b64decode` (его `binascii.Error`
    наследует `ValueError`), недопустимое `n` — сам `scrypt`. Любая из этих
    ошибок на одной битой строке `password_hash` иначе превращала бы вход
    этого пользователя в вечную пятисотку вместо честного «неверный пароль».
    """
    try:
        algorithm, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if algorithm != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt_b64),
            n=int(n),
            r=int(r),
            p=int(p),
        )
        expected = base64.b64decode(digest_b64)
    except ValueError:
        return False
    return secrets.compare_digest(digest, expected)


def _password_min(role: str) -> int:
    """Родительский пароль длиннее детского: под ним виден весь семейный контур."""
    return PARENT_PASSWORD_MIN if role == "parent" else CHILD_PASSWORD_MIN


def insert_account(
    conn: sqlite3.Connection,
    login: str,
    password: str,
    role: str,
    child_id: int | None,
    now: datetime,
) -> int:
    """Вставка без фиксации — чтобы вызвать её внутри чужой транзакции.

    Ученик и его вход заводятся вместе и целиком: `add_child` открывает одну
    транзакцию на обе строки. Со своим `commit()` внутри вход фиксировался бы
    раньше, чем станет ясно, что ученик записался, — и занятый логин оставлял
    бы за собой учётную запись без ученика.
    """
    # Invalid, а не ValueError: роль приходит формой (родитель заводит и второй
    # родительский вход, и детский), а ожидаемая ошибка ввода — это 400.
    if role not in ROLES:
        raise Invalid("Такой роли нет: вход бывает родительский или ученика.")
    cursor = conn.execute(
        "INSERT INTO account (login, password_hash, role, child_id, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            clean_login(login),
            hash_password(clean_password(password, min_length=_password_min(role))),
            role,
            child_id,
            now.isoformat(),
        ),
    )
    return int(cursor.lastrowid)


def create_account(
    conn: sqlite3.Connection,
    login: str,
    password: str,
    role: str,
    child_id: int | None,
    now: datetime,
) -> int:
    """Отдельный вход: второй родительский или добавленный ученику задним числом."""
    with conn:
        return insert_account(conn, login, password, role, child_id, now)


def authenticate(conn: sqlite3.Connection, login: str, password: str) -> sqlite3.Row | None:
    # Регистр складывает Python, а не `COLLATE NOCASE`: тот знает только
    # латиницу, и «МАША» с Caps Lock на планшете получала отказ, неотличимый от
    # неверного пароля. В базе логины хранятся уже нормализованными.
    row = conn.execute(
        "SELECT * FROM account WHERE login = ?", (normalise_login(login),)
    ).fetchone()
    if row is None:
        # Пароль всё равно хэшируется: иначе несуществующий логин отвечает
        # заметно быстрее существующего, и логины можно перебрать по времени.
        hash_password(password)
        return None
    return row if verify_password(password, row["password_hash"]) else None


def list_accounts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT id, login, role, child_id, created_at FROM account ORDER BY id")
    )


def end_all_sessions(conn: sqlite3.Connection, account_id: int) -> None:
    """Завершить все входы этой учётной записи, не трогая пароль.

    Детская сессия живёт 180 дней, и единственным способом отозвать её с
    потерянного или отданного планшета была смена пароля — то есть семилетке
    приходилось учить новый пароль из-за чужого устройства. Счётчик в записи
    попадает в cookie: старые cookie перестают сходиться с ним и умирают все
    разом, включая скопированные. «Выйти» на устройстве удаляет cookie только
    в этом браузере.
    """
    updated = conn.execute(
        "UPDATE account SET session_version = session_version + 1 WHERE id = ?",
        (account_id,),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такой учётной записи нет.")


def set_login(conn: sqlite3.Connection, account_id: int, login: str) -> None:
    """Сменить логин. Пароль при этом не трогается — сессии остаются жить."""
    updated = conn.execute(
        "UPDATE account SET login = ? WHERE id = ?", (clean_login(login), account_id)
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такой учётной записи нет.")


def set_password(conn: sqlite3.Connection, account_id: int, password: str) -> None:
    row = conn.execute("SELECT role FROM account WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        raise NotFound("Такой учётной записи нет.")
    conn.execute(
        "UPDATE account SET password_hash = ? WHERE id = ?",
        (hash_password(clean_password(password, min_length=_password_min(row["role"]))), account_id),
    )
    conn.commit()


def _main() -> None:
    """python -m app.accounts --add-parent <login>

    Первая учётная запись заводится здесь, а не в интерфейсе: до неё войти
    некому. Пароль читается со stdin и в argv не попадает — там его видно
    в `ps` и в истории команд.
    """
    import getpass

    from app.clock import now
    from app.config import get_settings
    from app.db import connect

    if len(sys.argv) != 3 or sys.argv[1] != "--add-parent":
        raise SystemExit("использование: python -m app.accounts --add-parent <login>")

    password = getpass.getpass("пароль: ")
    if password != getpass.getpass("ещё раз: "):
        raise SystemExit("пароли не совпали")

    # Ожидаемые ошибки — занятый логин, пробел в логине, пароль из пробелов —
    # печатаются строкой, а не трассировкой: команду выполняют один раз по
    # инструкции, и стек вызовов там читается как поломка сервиса. Проверки и
    # тексты те же, что у форм: границы живут в validation, перевод ошибок БД —
    # в errors.
    try:
        clean_password(password, min_length=PARENT_PASSWORD_MIN)
        conn = connect(get_settings().db_path)
        account_id = create_account(
            conn, sys.argv[2], password, role="parent", child_id=None, now=now()
        )
    except Invalid as error:
        raise SystemExit(str(error)) from None
    except sqlite3.IntegrityError as error:
        raise SystemExit(translate_integrity_error(error)[1]) from None
    print(f"создана родительская учётная запись #{account_id}")


if __name__ == "__main__":
    _main()
