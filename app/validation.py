"""Проверки ввода на границе web/store — одни и те же для форм и для CLI.

Атрибуты `min`, `max` и `maxlength` в HTML — удобство, а не проверка: форму
отправляет кто угодно и чем угодно, поэтому сервер принимал пробельное имя,
класс 999, год 1 и пароль из четырёх пробелов. Проверки живут здесь, а не в
роутах, чтобы `python -m app.accounts` и будущий импорт получали ровно те же
границы.
"""

import unicodedata
from datetime import date, time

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
PERIOD_NAME_MAX = 100
ROOM_MAX = 30
NOTE_MAX = 200
WEEKDAY_MIN, WEEKDAY_MAX = 1, 7
LESSON_NO_MIN, LESSON_NO_MAX = 0, 12
WEEK_PARITIES = ("every", "odd", "even")
BOOK_KINDS = ("textbook", "workbook", "tests")
# «с. 14 № 5», «упр. 12», «задание 3 (б)» — запись у каждого предмета своя,
# поэтому место хранится строкой и на части не разбирается.
PLACE_MAX = 60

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


def clean_multiline_text(value: str | None, *, field: str, max_length: int) -> str:
    """Текст, в котором перевод строки — часть содержания, а не мусор.

    Условие задачи приходит из `textarea` и с фотографии, и в обоих случаях
    оно многострочное: «У Маши было 36 конфет.\\nОна отдала треть». `clean_text`
    отвергает все управляющие символы разом, поэтому распознанная задача
    получала «поле содержит недопустимые символы» и разбор не начинался вовсе
    (поймано на живом 2026-09-07). Переводы строки здесь разрешены, `\\r\\n`
    приводится к `\\n`, остальные управляющие по-прежнему запрещены — они
    ломают разметку списков и обрывают строку внутри SQLite.

    Табуляция тоже содержание: текст страницы PDF приходит с ней, и таблица
    значений из учебника отвергалась тем же отказом.
    """
    text = (value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise Invalid(f"Заполните поле «{field}».")
    if len(text) > max_length:
        raise Invalid(f"Поле «{field}» длиннее {max_length} знаков.")
    if (_CONTROL - {"\n", "\t"}) & set(text):
        raise Invalid(f"Поле «{field}» содержит недопустимые символы.")
    return text


def clip_text(value: str, *, max_length: int) -> str:
    """Обрезать текст до границы, честно пометив обрыв многоточием.

    Для условия задачи, собранного из поля и вложений: страница PDF на четыре
    тысячи знаков переваливала границу `TASK_TEXT_MAX`, и ошибка «Поле „Задача“
    длиннее 2000 знаков» приходила уже после распознавания и удаления
    оригинала — ребёнок терял и вложение, и работу модели. Обрезка лучше
    отказа: условие задачи стоит в начале страницы, а не в конце.
    """
    text = value.strip()
    if len(text) <= max_length:
        return text
    return text[: max_length - 1].rstrip() + "…"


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


def clean_date(value: str | date | None, *, field: str) -> str:
    """Дата как `YYYY-MM-DD`. Проверяется разбором, а не длиной строки.

    Формат в базе текстовый, потому что SQLite не знает типа даты, и сравнение
    `date_from <= ?` работает только на ISO-виде. «2026-13-45» проходит и длину,
    и шаблон `____-__-__`, поэтому единственная надёжная проверка — разбор.
    """
    if isinstance(value, date):
        return value.isoformat()
    text = (value or "").strip()
    if not text:
        raise Invalid(f"Заполните поле «{field}».")
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise Invalid(f"Поле «{field}»: дата пишется как 2026-09-07.") from None


def clean_optional_time(value: str | None, *, field: str) -> str | None:
    """Время урока как `HH:MM`. Пустое — «не задано»: время знает не всякая школа."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = time.fromisoformat(text)
    except ValueError:
        raise Invalid(f"Поле «{field}»: время пишется как 08:30.") from None
    if parsed.second or parsed.microsecond:
        raise Invalid(f"Поле «{field}»: время пишется как 08:30.")
    return parsed.strftime("%H:%M")


def clean_weekday(value: int | None) -> int:
    return clean_int(value, field="День недели", minimum=WEEKDAY_MIN, maximum=WEEKDAY_MAX)


def clean_lesson_no(value: int | None) -> int:
    return clean_int(value, field="Номер урока", minimum=LESSON_NO_MIN, maximum=LESSON_NO_MAX)


def clean_week_parity(value: str | None) -> str:
    parity = (value or "every").strip()
    if parity not in WEEK_PARITIES:
        raise Invalid("Неизвестная чётность недели.")
    return parity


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


def clean_isbn(value: str | None) -> str | None:
    """ISBN книги: 13 или 10 знаков, дефисы и пробелы не в счёт. Пусто — «нет».

    ISBN — единственный точный идентификатор издания: «Математика. 5 класс.
    Часть 1» Виленкина существует в нескольких вёрстках с разной нумерацией
    задач, и различить их по названию с авторами нельзя. Хранится он в
    нормальном виде — без дефисов: расставляют их все по-разному, и поиск по
    введённому «978-5-09-…» не находил бы «9785090…».

    Контрольная цифра проверяется: опечатка в одном знаке даёт формально
    правильный по длине номер чужой книги, и такой ISBN хуже отсутствующего.
    """
    digits = "".join(char for char in (value or "") if not char.isspace() and char != "-")
    if not digits:
        return None
    if len(digits) == 13 and digits.isdigit():
        checksum = sum(int(digit) * (1 if position % 2 == 0 else 3)
                       for position, digit in enumerate(digits[:12]))
        if (10 - checksum % 10) % 10 == int(digits[12]):
            return digits
    elif len(digits) == 10 and digits[:9].isdigit() and (digits[9].isdigit() or digits[9] in "Xx"):
        checksum = sum(int(digit) * (10 - position) for position, digit in enumerate(digits[:9]))
        tail = 10 if digits[9] in "Xx" else int(digits[9])
        if (checksum + tail) % 11 == 0:
            return digits.upper()
    raise Invalid("ISBN не сходится — проверьте номер на обороте обложки.")


def clean_book_kind(value: str | None) -> str:
    """Вид книги: учебник, рабочая тетрадь или сборник тестов.

    Пусто — учебник: так заведены все записи до появления тетрадей, и так
    приходит форма, в которой поле не показывают.
    """
    kind = (value or "textbook").strip()
    if kind not in BOOK_KINDS:
        raise Invalid("Вид книги — учебник, рабочая тетрадь или сборник тестов.")
    return kind
