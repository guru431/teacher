"""Проверки ввода на границе web/store — одни и те же для форм и для CLI.

Атрибуты `min`, `max` и `maxlength` в HTML — удобство, а не проверка: форму
отправляет кто угодно и чем угодно, поэтому сервер принимал пробельное имя,
класс 999, год 1 и пароль из четырёх пробелов. Проверки живут здесь, а не в
роутах, чтобы `python -m app.accounts` и будущий импорт получали ровно те же
границы.
"""

import unicodedata

from app.errors import Invalid

NAME_MAX = 80
FULL_NAME_MAX = 160
SUBJECT_MAX = 100
TITLE_MAX = 200
AUTHORS_MAX = 200
EDITION_MAX = 100
CHAPTER_NUMBER_MAX = 30
LOGIN_MAX = 64
LOGIN_MIN = 2
PASSWORD_MAX = 256
CHILD_PASSWORD_MIN = 4
PARENT_PASSWORD_MIN = 8
GRADE_MIN, GRADE_MAX = 1, 11
SCHOOL_YEAR_MIN, SCHOOL_YEAR_MAX = 2020, 2100
PUBLISH_YEAR_MIN, PUBLISH_YEAR_MAX = 1900, 2100

# Управляющие символы: перевод строки в имени ломает разметку списков и логов,
# а «пустой» символ вроде \x00 обрывает строку внутри SQLite.
_CONTROL = {chr(code) for code in range(32)} | {"\x7f"}


def clean_text(value: str | None, *, field: str, max_length: int) -> str:
    """Обязательная строка: без пробелов по краям, непустая, не длиннее лимита."""
    text = (value or "").strip()
    if not text:
        raise Invalid(f"Заполните поле «{field}».")
    if len(text) > max_length:
        raise Invalid(f"Поле «{field}» длиннее {max_length} знаков.")
    if _CONTROL & set(text):
        raise Invalid(f"Поле «{field}» содержит недопустимые символы.")
    return text


def clean_optional_text(value: str | None, *, field: str, max_length: int) -> str | None:
    """Необязательная строка. Пустая и пробельная одинаково означают «не задано»."""
    if value is None or not value.strip():
        return None
    return clean_text(value, field=field, max_length=max_length)


def clean_int(value: int | None, *, field: str, minimum: int, maximum: int) -> int:
    if value is None:
        raise Invalid(f"Заполните поле «{field}».")
    if not minimum <= value <= maximum:
        raise Invalid(f"Поле «{field}»: допустимы значения от {minimum} до {maximum}.")
    return value


def clean_optional_int(
    value: int | None, *, field: str, minimum: int, maximum: int
) -> int | None:
    if value is None:
        return None
    return clean_int(value, field=field, minimum=minimum, maximum=maximum)


def clean_grade(value: int | None) -> int:
    return clean_int(value, field="Класс", minimum=GRADE_MIN, maximum=GRADE_MAX)


def clean_school_year(value: int | None) -> int:
    return clean_int(
        value, field="Учебный год", minimum=SCHOOL_YEAR_MIN, maximum=SCHOOL_YEAR_MAX
    )


def clean_publish_year(value: int | None) -> int | None:
    return clean_optional_int(
        value, field="Год издания", minimum=PUBLISH_YEAR_MIN, maximum=PUBLISH_YEAR_MAX
    )


def normalise_login(value: str | None) -> str:
    """Логин к одному виду: NFC и складывание регистра — до всякого запроса.

    Уникальность логина «без учёта регистра» держал `COLLATE NOCASE`, а он
    складывает 26 латинских букв и ничего больше: «Маша» и «маша» жили в базе
    как две разные записи, а вход под «МАША» отвечал «неверный логин или
    пароль» — неотличимо от неверного пароля. Семья русскоязычная, и завести
    кириллический логин ничто не мешает.

    NFC потому, что «й» набирается и одним символом, и «и» с комбинирующей
    краткой: без нормализации это два разных логина с одинаковым видом.

    Отдельно от `clean_login`: `authenticate` и счётчик перебора приводят
    присланную строку к тому же виду, но не проверяют её на длину — там любой
    ввод означает «неверный логин или пароль», а не ошибку заполнения формы.
    """
    return unicodedata.normalize("NFC", (value or "").strip()).casefold()


def clean_login(value: str | None) -> str:
    """Логин: без пробелов внутри — иначе «маша » и «маша» выглядят одинаково."""
    login = normalise_login(value)
    if len(login) < LOGIN_MIN:
        raise Invalid("Логин короче двух знаков.")
    if len(login) > LOGIN_MAX:
        raise Invalid(f"Логин длиннее {LOGIN_MAX} знаков.")
    if any(char.isspace() for char in login) or _CONTROL & set(login):
        raise Invalid("В логине нельзя использовать пробелы.")
    return login


def clean_password(value: str | None, *, min_length: int = CHILD_PASSWORD_MIN) -> str:
    """Пароль не обрезается: пробел внутри — часть пароля. Но целиком из пробелов — не пароль."""
    password = value or ""
    if len(password) < min_length or not password.strip():
        raise Invalid(f"Пароль короче {min_length} знаков.")
    if len(password) > PASSWORD_MAX:
        raise Invalid(f"Пароль длиннее {PASSWORD_MAX} знаков.")
    return password
