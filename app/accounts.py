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

from app.errors import NotFound
from app.validation import (
    CHILD_PASSWORD_MIN,
    PARENT_PASSWORD_MIN,
    clean_login,
    clean_password,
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


def create_account(
    conn: sqlite3.Connection,
    login: str,
    password: str,
    role: str,
    child_id: int | None,
    now: datetime,
) -> int:
    if role not in ROLES:
        raise ValueError(f"неизвестная роль: {role}")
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
    conn.commit()
    return int(cursor.lastrowid)


def authenticate(conn: sqlite3.Connection, login: str, password: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM account WHERE login = ?", (login.strip(),)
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
    # Порог берётся из validation, а не пишется числом: иначе CLI заводил бы
    # учётные записи, которые не проходят проверку в интерфейсе.
    if len(password) < PARENT_PASSWORD_MIN:
        raise SystemExit(f"пароль короче {PARENT_PASSWORD_MIN} знаков")
    if password != getpass.getpass("ещё раз: "):
        raise SystemExit("пароли не совпали")

    conn = connect(get_settings().db_path)
    account_id = create_account(
        conn, sys.argv[2], password, role="parent", child_id=None, now=now()
    )
    print(f"создана родительская учётная запись #{account_id}")


if __name__ == "__main__":
    _main()
