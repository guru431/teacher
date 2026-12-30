import hashlib
import json
import sqlite3
from datetime import datetime

from app.accounts import insert_account
from app.clock import local_date
from app.errors import Conflict, Invalid, NotFound
from app.validation import (
    FULL_NAME_MAX,
    GRADE_MAX,
    NAME_MAX,
    PUBLISH_YEAR_MAX,
    PUBLISH_YEAR_MIN,
    SUBJECT_MAX,
    clean_grade,
    clean_optional_int,
    clean_optional_text,
    clean_school_year,
    clean_text,
)

MOTIVATION_MODES = frozenset({"calm", "game"})
UI_PROFILES = frozenset({"auto", "junior", "senior"})
TEXT_SCALES = frozenset({"normal", "large"})
JUNIOR_GRADE_MAX = 4
# Учебный год начинается в сентябре.
SCHOOL_YEAR_START_MONTH = 9


def school_year_of(moment: datetime) -> int:
    """Год начала учебного года: сентябрь–декабрь — текущий, январь–август — прошлый.

    Год — именно начало, а не «нынешний календарный»: подпись «2026» посреди
    мая двусмысленна (2026/27 или 2025/26?), а зашитая в шаблон — ещё и неверна
    с января. Момент передаётся аргументом: часы читает только `app.clock`.
    """
    day = local_date(moment)
    return day.year if day.month >= SCHOOL_YEAR_START_MONTH else day.year - 1


def add_child(
    conn: sqlite3.Connection,
    name: str,
    grade: int,
    *,
    login: str,
    password: str,
    now: datetime,
    birth_year: int | None = None,
) -> int:
    """Ученик и его вход — одна операция и одна транзакция.

    Раздельно их заводить больше нельзя. Сервис семейный: ученик, в которого
    нельзя войти, — это половина записи, и она молча появлялась при каждом
    добавлении ребёнка, потому что вход жил отдельной формой в конце списка
    настроек. Пароль ребёнку назначает родитель (за первоклассника — вводит
    сам), поэтому оба поля обязательны, а не «можно потом».

    Целиком или никак: занятый логин не должен оставлять после себя ученика
    без входа, а ошибка в имени — вход без ученика.
    """
    with conn:
        cursor = conn.execute(
            "INSERT INTO child (name, grade, birth_year) VALUES (?, ?, ?)",
            (
                clean_text(name, field="Имя", max_length=NAME_MAX),
                clean_grade(grade),
                clean_optional_int(
                    birth_year,
                    field="Год рождения",
                    minimum=PUBLISH_YEAR_MIN,
                    maximum=PUBLISH_YEAR_MAX,
                ),
            ),
        )
        child_id = int(cursor.lastrowid)
        insert_account(conn, login, password, "child", child_id, now)
    return child_id


def list_children(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM child ORDER BY id"))


def update_child(conn: sqlite3.Connection, child_id: int, name: str, grade: int) -> None:
    """Имя и класс. Проверки те же, что при добавлении: границы живут в одном месте."""
    updated = conn.execute(
        "UPDATE child SET name = ?, grade = ? WHERE id = ?",
        (clean_text(name, field="Имя", max_length=NAME_MAX), clean_grade(grade), child_id),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого ученика нет.")


def set_child_view(
    conn: sqlite3.Connection,
    child_id: int,
    *,
    ui_profile: str,
    text_scale: str,
    high_contrast: bool,
    reduce_motion: bool,
    theme: str = "light",
    density: str = "comfortable",
    motivation_mode: str | None = None,
    tts_enabled: bool | None = None,
) -> None:
    """Как выглядит экран этого ребёнка. Настройка на ребёнка, а не на устройство."""
    if ui_profile not in UI_PROFILES:
        raise Invalid("Неизвестный вид экрана.")
    if text_scale not in TEXT_SCALES:
        raise Invalid("Неизвестный размер текста.")
    if motivation_mode is not None and motivation_mode not in MOTIVATION_MODES:
        raise Invalid("Неизвестный режим мотивации.")
    validate_appearance(theme, density)
    updated = conn.execute(
        "UPDATE child SET ui_profile = ?, text_scale = ?, high_contrast = ?,"
        " reduce_motion = ?, theme = ?, density = ?, motivation_mode = COALESCE(?, motivation_mode),"
        " tts_enabled = COALESCE(?, tts_enabled) WHERE id = ?",
        (ui_profile, text_scale, int(high_contrast), int(reduce_motion), theme, density,
         motivation_mode, tts_enabled, child_id),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого ученика нет.")


def validate_appearance(theme: str, density: str) -> None:
    if theme not in ("light", "dark", "system") or density not in ("comfortable", "compact"):
        raise Invalid("Неизвестная тема или плотность экрана.")


def view_classes(child: sqlite3.Row) -> str:
    """Классы оформления для <body>. 'auto' решается по классу школы.

    Первоклассник ещё медленно читает, пятикласснику нужен компактный экран, а
    системная настройка устройства не годится: планшет в семье общий.
    """
    profile = child["ui_profile"]
    if profile == "auto":
        profile = "junior" if child["grade"] <= JUNIOR_GRADE_MAX else "senior"
    classes = [f"view-{profile}"]
    if child["text_scale"] == "large":
        classes.append("text-large")
    if child["high_contrast"]:
        classes.append("contrast-high")
    if child["reduce_motion"]:
        classes.append("motion-calm")
    return " ".join(classes)


def set_motivation_mode(conn: sqlite3.Connection, child_id: int, mode: str) -> None:
    # `Invalid`, а не `ValueError`: режим приходит формой, и ошибку ввода
    # переводит в 400 обработчик `Invalid` в main.py. `ValueError` ни в один
    # обработчик не входит — родитель получал пятисотку вместо понятного текста.
    if mode not in MOTIVATION_MODES:
        raise Invalid("Неизвестный режим мотивации.")
    updated = conn.execute(
        "UPDATE child SET motivation_mode = ? WHERE id = ?", (mode, child_id)
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого ученика нет.")


def add_teacher(
    conn: sqlite3.Connection,
    full_name: str,
    short_name: str | None = None,
    contact: str | None = None,
    *,
    commit: bool = True,
) -> int:
    cursor = conn.execute(
        "INSERT INTO teacher (full_name, short_name, contact) VALUES (?, ?, ?)",
        (
            clean_text(full_name, field="Полное имя", max_length=FULL_NAME_MAX),
            clean_optional_text(short_name, field="Короткая подпись", max_length=NAME_MAX),
            clean_optional_text(contact, field="Контакт", max_length=FULL_NAME_MAX),
        ),
    )
    if commit:
        conn.commit()
    return int(cursor.lastrowid)


# Предметы прошлого года, которые перейдут в новый; параметры — прошлый год и
# новый. Предмет нового года можно завести заранее (`add_subject`), и перенос заводил
# его второй раз: уникальности у `subject` нет. Одноимённый — тот же предмет:
# так же их сопоставляет `copy_period`.
_CARRIED_OVER = (
    "s.year = ? AND NOT EXISTS (SELECT 1 FROM subject n"
    " WHERE n.child_id = s.child_id AND n.name = s.name AND n.year = ?)"
)


def _carried_subjects(conn: sqlite3.Connection, year: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT s.id, s.child_id, s.name, s.teacher_id, i.token FROM subject s"
        " LEFT JOIN deletion_identity i ON i.table_name = 'subject' AND i.record_id = s.id"
        f" WHERE {_CARRIED_OVER} ORDER BY s.id",
        (year - 1, year),
    ).fetchall()


def school_year_plan(conn: sqlite3.Connection, year: int) -> dict:
    """Что произойдёт при переходе на учебный год `year`. Ничего не меняет.

    Отдельно от самого перехода: он необратим, и родитель должен видеть список
    заранее — кого в какой класс и сколько предметов перенесётся.
    """
    children = conn.execute(
        "SELECT c.id, c.name, c.grade, c.active_year, i.token FROM child c"
        " LEFT JOIN deletion_identity i ON i.table_name = 'child' AND i.record_id = c.id ORDER BY c.id"
    ).fetchall()
    subjects = _carried_subjects(conn, year)
    started = conn.execute("SELECT 1 FROM school_year WHERE year = ?", (year,)).fetchone() is not None
    snapshot = json.dumps(
        [year, started, [tuple(row) for row in children], [tuple(row) for row in subjects]]
    )
    return {
        "year": year,
        "children": [
            {"name": row["name"], "grade": row["grade"], "next_grade": min(row["grade"] + 1, GRADE_MAX)}
            for row in children
        ],
        "subjects": len(subjects),
        "started": started,
        "stamp": hashlib.sha256(snapshot.encode()).hexdigest(),
    }


def start_school_year(
    conn: sqlite3.Connection, year: int, moment: datetime, *, copy_subjects: bool,
    stamp: str | None = None,
) -> dict[str, int]:
    """Перевести детей в следующий класс и, если нужно, перенести предметы.

    Каждый сентябрь класс ребёнка приходилось либо перезаводить руками, либо
    жить с прошлогодним на карточке: `grade` не менялся ниоткуда, а у предметов
    есть `year`, но нет понятия «прошлый».

    Одиннадцатиклассник остаётся в одиннадцатом: школа кончилась, а `grade`
    ограничен схемой. Копируются предметы с их учителями — то, что у ребёнка
    остаётся из года в год. Книги не копируются: шестикласснику учебник пятого
    класса не нужен, а копия учебника без файла и без глав — это запись, ради
    которой родитель всё равно идёт заново. Прежняя реализация копировала их
    списком колонок «title, authors, edition, year», из-за чего рабочая тетрадь
    становилась учебником (`kind` появился позже), ISBN пропадал, а файл и часы
    распознавания не переезжали никуда.

    Целиком или никак: перевод классов без переноса предметов оставил бы
    карточки полупустыми, и понять, докуда дошло, было бы нечем.
    """
    moved: dict[str, int] = {"children": 0, "subjects": 0}
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if stamp is not None and (
            year != school_year_of(moment) or stamp != school_year_plan(conn, year)["stamp"]
        ):
            raise Conflict("План перехода изменился. Проверьте его и подтвердите ещё раз.")
        started = conn.execute(
            "INSERT OR IGNORE INTO school_year (year, started_at) VALUES (?, ?)",
            (year, moment.isoformat()),
        )
        if not started.rowcount:
            raise Conflict(f"Учебный год {year}/{(year + 1) % 100:02d} уже начат.")

        moved["children"] = conn.execute(
            "UPDATE child SET grade = grade + 1 WHERE grade < ?", (GRADE_MAX,)
        ).rowcount
        # Явный переход — единственное, что двигает действующий год само, и от
        # переноса предметов он не зависит. Прежде без переноса год оставался
        # прошлым: предметы нового года, заведённые после перехода руками, в
        # рабочие списки не попадали. Пока новый год пуст, списки держатся на
        # прошлом (`active_year`), а первый же предмет нового их переключает.
        conn.execute("UPDATE child SET active_year = ?", (year,))
        if not copy_subjects:
            return moved

        for subject in _carried_subjects(conn, year):
            conn.execute(
                "INSERT INTO subject (child_id, name, year, teacher_id) VALUES (?, ?, ?, ?)",
                (subject["child_id"], subject["name"], year, subject["teacher_id"]),
            )
            moved["subjects"] += 1
    return moved


def update_teacher(
    conn: sqlite3.Connection, teacher_id: int, full_name: str, short_name: str | None
) -> None:
    updated = conn.execute(
        "UPDATE teacher SET full_name = ?, short_name = ? WHERE id = ?",
        (
            clean_text(full_name, field="Полное имя", max_length=FULL_NAME_MAX),
            clean_optional_text(short_name, field="Короткая подпись", max_length=NAME_MAX),
            teacher_id,
        ),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого учителя нет.")


def add_subject(
    conn: sqlite3.Connection,
    child_id: int,
    name: str,
    year: int,
    teacher_id: int | None = None,
    *,
    teacher_name: str | None = None,
) -> int:
    chosen = clean_school_year(year)
    name = clean_text(name, field="Название предмета", max_length=SUBJECT_MAX)
    if teacher_id is not None and teacher_name and teacher_name.strip():
        raise Invalid("Выберите учителя из списка или введите новое имя.")
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if teacher_name and teacher_name.strip():
            full_name = clean_text(teacher_name, field="Полное имя", max_length=FULL_NAME_MAX)
            existing = conn.execute(
                "SELECT id FROM teacher WHERE full_name = ? ORDER BY id LIMIT 1", (full_name,)
            ).fetchone()
            teacher_id = existing["id"] if existing else add_teacher(conn, full_name, commit=False)
        cursor = conn.execute(
            "INSERT INTO subject (child_id, name, year, teacher_id) VALUES (?, ?, ?, ?)",
            (child_id, name, chosen, teacher_id),
        )
        # Первый предмет закрепляет учебный год; дальше его меняет явный переход.
        conn.execute(
            "UPDATE child SET active_year = ? WHERE id = ? AND active_year IS NULL",
            (chosen, child_id),
        )
    return int(cursor.lastrowid)


def update_subject(
    conn: sqlite3.Connection,
    subject_id: int,
    name: str,
    year: int,
    teacher_id: int | None,
) -> None:
    """Название, учебный год и учитель. Ребёнок не меняется: это был бы перенос
    предмета между детьми вместе с учебниками и главами — другая операция."""
    updated = conn.execute(
        "UPDATE subject SET name = ?, year = ?, teacher_id = ? WHERE id = ?",
        (
            clean_text(name, field="Название предмета", max_length=SUBJECT_MAX),
            clean_school_year(year),
            teacher_id,
            subject_id,
        ),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого предмета нет.")


def active_year(conn: sqlite3.Connection, child_id: int) -> int | None:
    """Учебный год, по которому ребёнок учится сейчас. None — предметов нет.

    Год хранится явно (`child.active_year`), а не считается как максимум по
    справочнику предметов. Максимум ломался от любой записи будущего года:
    заведённая заранее биология 2027-го или опечатка в правке одного предмета
    скрывали всю действующую программу — в рабочих списках оставалась она одна,
    хотя ни перехода через «Новый учебный год», ни выбора родителя не было.

    Год по часам тоже не годится: семья может не нажать «начать учебный год» до
    октября, и календарь объявил бы активным год, которого в базе нет вовсе.
    Поэтому год закрепляется за ребёнком при первом же его предмете и меняется
    только явно. Если записанный год опустел (предметы удалили), берётся самый
    поздний из оставшихся — иначе списки были бы пусты при живых записях.
    """
    row = conn.execute(
        "SELECT active_year FROM child WHERE id = ?", (child_id,)
    ).fetchone()
    chosen = row["active_year"] if row is not None else None
    if chosen is not None and conn.execute(
        "SELECT 1 FROM subject WHERE child_id = ? AND year = ?", (child_id, chosen)
    ).fetchone():
        return int(chosen)
    fallback = conn.execute(
        "SELECT MAX(year) AS year FROM subject WHERE child_id = ?", (child_id,)
    ).fetchone()
    return fallback["year"] if fallback and fallback["year"] is not None else None


def subject_years(conn: sqlite3.Connection, child_id: int) -> list[int]:
    """Учебные годы, по которым у ребёнка заведены предметы, от новых к старым."""
    return [
        int(row["year"])
        for row in conn.execute(
            "SELECT DISTINCT year FROM subject WHERE child_id = ? ORDER BY year DESC",
            (child_id,),
        )
    ]


def set_active_year(conn: sqlite3.Connection, child_id: int, year: int) -> None:
    """Переключить действующий учебный год ребёнка.

    Нужен там, где переход через «Новый учебный год» не подходит: год заведён
    заранее, или его выставила опечатка, которую поправили. Пустой год выбрать
    нельзя — это ровно то состояние, из-за которого списки пустели.
    """
    chosen = clean_school_year(year)
    if not conn.execute(
        "SELECT 1 FROM subject WHERE child_id = ? AND year = ?", (child_id, chosen)
    ).fetchone():
        raise Invalid("В этом учебном году у ученика нет ни одного предмета.")
    updated = conn.execute(
        "UPDATE child SET active_year = ? WHERE id = ?", (chosen, child_id)
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого ученика нет.")


def list_subjects(
    conn: sqlite3.Connection, child_id: int, *, all_years: bool = False
) -> list[sqlite3.Row]:
    """Предметы ребёнка. По умолчанию — только текущего учебного года.

    Переход на новый год заводит новые строки, а прошлогодние остаются: так и
    задумано, история никуда не девается. Но выбирались они все и без года в
    подписи — после перехода 2026→2027 в каждой форме стояли две «Математики»,
    неразличимые на вид, каждая со своими книгами и своей текущей главой.

    `all_years=True` — выгрузке, удалению и поиску год безразличен.
    """
    if all_years:
        return list(
            conn.execute(
                "SELECT s.*, t.full_name AS teacher_name"
                " FROM subject s LEFT JOIN teacher t ON t.id = s.teacher_id"
                " WHERE s.child_id = ? ORDER BY s.year DESC, s.name",
                (child_id,),
            )
        )
    year = active_year(conn, child_id)
    if year is None:
        return []
    return list(
        conn.execute(
            "SELECT s.*, t.full_name AS teacher_name"
            " FROM subject s LEFT JOIN teacher t ON t.id = s.teacher_id"
            " WHERE s.child_id = ? AND s.year = ? ORDER BY s.name",
            (child_id, year),
        )
    )
