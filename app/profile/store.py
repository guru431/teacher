import sqlite3

from app.errors import Invalid, NotFound
from app.validation import (
    FULL_NAME_MAX,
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


def add_child(
    conn: sqlite3.Connection, name: str, grade: int, birth_year: int | None = None
) -> int:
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
    conn.commit()
    return int(cursor.lastrowid)


def list_children(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM child ORDER BY id"))


def set_child_view(
    conn: sqlite3.Connection,
    child_id: int,
    *,
    ui_profile: str,
    text_scale: str,
    high_contrast: bool,
    reduce_motion: bool,
) -> None:
    """Как выглядит экран этого ребёнка. Настройка на ребёнка, а не на устройство."""
    if ui_profile not in UI_PROFILES:
        raise Invalid("Неизвестный вид экрана.")
    if text_scale not in TEXT_SCALES:
        raise Invalid("Неизвестный размер текста.")
    updated = conn.execute(
        "UPDATE child SET ui_profile = ?, text_scale = ?, high_contrast = ?,"
        " reduce_motion = ? WHERE id = ?",
        (ui_profile, text_scale, int(high_contrast), int(reduce_motion), child_id),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого ученика нет.")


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
    if mode not in MOTIVATION_MODES:
        raise ValueError(f"неизвестный режим мотивации: {mode}")
    conn.execute("UPDATE child SET motivation_mode = ? WHERE id = ?", (mode, child_id))
    conn.commit()


def add_teacher(
    conn: sqlite3.Connection,
    full_name: str,
    short_name: str | None = None,
    contact: str | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO teacher (full_name, short_name, contact) VALUES (?, ?, ?)",
        (
            clean_text(full_name, field="Полное имя", max_length=FULL_NAME_MAX),
            clean_optional_text(short_name, field="Короткая подпись", max_length=NAME_MAX),
            clean_optional_text(contact, field="Контакт", max_length=FULL_NAME_MAX),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def add_subject(
    conn: sqlite3.Connection,
    child_id: int,
    name: str,
    year: int,
    teacher_id: int | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO subject (child_id, name, year, teacher_id) VALUES (?, ?, ?, ?)",
        (
            child_id,
            clean_text(name, field="Название предмета", max_length=SUBJECT_MAX),
            clean_school_year(year),
            teacher_id,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def list_subjects(conn: sqlite3.Connection, child_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT s.*, t.full_name AS teacher_name"
            " FROM subject s LEFT JOIN teacher t ON t.id = s.teacher_id"
            " WHERE s.child_id = ? ORDER BY s.name",
            (child_id,),
        )
    )
