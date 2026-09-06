"""Расписание: периоды действия, сетка «день × урок», разовые замены.

Календарь сюда приходит аргументом — ни одна функция не читает часы сама,
иначе «что сегодня» проверялось бы только сегодняшним днём.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from app.errors import Conflict, Invalid, NotFound
from app.validation import (
    NOTE_MAX,
    PERIOD_NAME_MAX,
    ROOM_MAX,
    clean_date,
    clean_lesson_no,
    clean_optional_text,
    clean_optional_time,
    clean_text,
    clean_week_parity,
    clean_weekday,
)

WEEKDAY_NAMES = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)


@dataclass(frozen=True)
class Lesson:
    """Урок в конкретный день — уже с учётом чётности и замен.

    Не строка таблицы: перенесённый урок собирается из слота и замены, а
    добавленный слота не имеет вовсе. Поэтому у него есть `status`, и экраны
    показывают, почему день отличается от обычного.
    """

    lesson_no: int
    subject_id: int
    subject_name: str
    teacher_name: str | None
    time_from: str | None
    time_to: str | None
    room: str | None
    note: str | None
    status: str
    """`normal` | `moved-in` | `moved-out` | `cancelled` | `added`"""

    slot_id: int | None = None


def monday_of(day: date) -> date:
    return day - timedelta(days=day.isoweekday() - 1)


def parity_on(anchor: date, day: date) -> str:
    """Чётность недели, в которую попал `day`, считая от якоря периода.

    Неделя якоря — нечётная. Считается от понедельников, а не от разницы дней:
    иначе якорь, поставленный на среду, сдвигал бы границу чётности на середину
    недели. ISO-номер недели для этого не годится — школьная «первая неделя» не
    обязана с ним совпадать, а на границе года он ещё и перескакивает.
    """
    weeks = (monday_of(day) - monday_of(anchor)).days // 7
    return "odd" if weeks % 2 == 0 else "even"


def add_period(
    conn: sqlite3.Connection,
    child_id: int,
    name: str,
    date_from: str | date,
    date_to: str | date,
    parity_anchor_date: str | date | None = None,
) -> int:
    """Период действия расписания: четверть, полугодие, «до конца года».

    Якорь чётности по умолчанию — первый день периода: у большинства школ
    первая учебная неделя и есть нечётная.
    """
    begins = clean_date(date_from, field="Начало периода")
    ends = clean_date(date_to, field="Конец периода")
    if begins > ends:
        raise Invalid("Период заканчивается раньше, чем начинается.")
    anchor = clean_date(parity_anchor_date or begins, field="Точка отсчёта чётности")
    title = clean_text(name, field="Название периода", max_length=PERIOD_NAME_MAX)

    # Проверка и запись — одной транзакцией, и она сразу берёт запись
    # (`BEGIN IMMEDIATE`): у обычной SQLite не блокирует читателя, и два
    # одновременных запроса оба видят «пересечений нет», после чего оба пишут.
    # Ограничением схемы пересечение диапазонов не выразить, поэтому больше
    # его никто не поймает. Проверки ввода — до блокировки, чтобы не держать
    # её ради разбора формы.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _refuse_overlap(conn, child_id, begins, ends, skip_id=None)
        cursor = conn.execute(
            "INSERT INTO schedule_period (child_id, name, date_from, date_to,"
            " parity_anchor_date) VALUES (?, ?, ?, ?, ?)",
            (child_id, title, begins, ends, anchor),
        )
    return int(cursor.lastrowid)


def _refuse_overlap(
    conn: sqlite3.Connection, child_id: int, begins: str, ends: str, *, skip_id: int | None
) -> None:
    """Два периода на один день — две сетки, и «что завтра» без ответа.

    Ограничением схемы это не выразить: SQLite не умеет исключающих ограничений
    по диапазону, а триггер прятал бы правило от того, кто читает store.
    """
    clash = conn.execute(
        "SELECT name, date_from, date_to FROM schedule_period"
        " WHERE child_id = ? AND id IS NOT ? AND date_from <= ? AND date_to >= ?",
        (child_id, skip_id, ends, begins),
    ).fetchone()
    if clash is not None:
        raise Conflict(
            f"Период пересекается с «{clash['name']}»"
            f" ({clash['date_from']} — {clash['date_to']})."
        )


def update_period(
    conn: sqlite3.Connection,
    period_id: int,
    name: str,
    date_from: str | date,
    date_to: str | date,
    parity_anchor_date: str | date | None = None,
) -> None:
    begins = clean_date(date_from, field="Начало периода")
    ends = clean_date(date_to, field="Конец периода")
    if begins > ends:
        raise Invalid("Период заканчивается раньше, чем начинается.")
    title = clean_text(name, field="Название периода", max_length=PERIOD_NAME_MAX)
    anchor = clean_date(parity_anchor_date or begins, field="Точка отсчёта чётности")

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT child_id FROM schedule_period WHERE id = ?", (period_id,)
        ).fetchone()
        if row is None:
            raise NotFound("Такого периода нет.")
        _refuse_overlap(conn, row["child_id"], begins, ends, skip_id=period_id)
        conn.execute(
            "UPDATE schedule_period SET name = ?, date_from = ?, date_to = ?,"
            " parity_anchor_date = ? WHERE id = ?",
            (title, begins, ends, anchor, period_id),
        )


def list_periods(conn: sqlite3.Connection, child_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM schedule_period WHERE child_id = ? ORDER BY date_from",
            (child_id,),
        )
    )


def period_on(conn: sqlite3.Connection, child_id: int, day: date) -> sqlite3.Row | None:
    """Период, накрывающий этот день. Их не может быть два — см. `_refuse_overlap`."""
    return conn.execute(
        "SELECT * FROM schedule_period"
        " WHERE child_id = ? AND date_from <= ? AND date_to >= ?",
        (child_id, day.isoformat(), day.isoformat()),
    ).fetchone()


def add_slot(
    conn: sqlite3.Connection,
    period_id: int,
    weekday: int,
    lesson_no: int,
    subject_id: int,
    *,
    teacher_id: int | None = None,
    time_from: str | None = None,
    time_to: str | None = None,
    week_parity: str = "every",
    room: str | None = None,
    note: str | None = None,
) -> int:
    day = clean_weekday(weekday)
    number = clean_lesson_no(lesson_no)
    parity = clean_week_parity(week_parity)
    begins = clean_optional_time(time_from, field="Начало урока")
    ends = clean_optional_time(time_to, field="Конец урока")
    where = clean_optional_text(room, field="Кабинет", max_length=ROOM_MAX)
    remark = clean_optional_text(note, field="Заметка", max_length=NOTE_MAX)

    # Как и у периодов: пару «every против odd» ловит только эта проверка,
    # уникальный индекс её не видит — значит она обязана идти под той же
    # блокировкой, что и вставка.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _refuse_parity_clash(conn, period_id, day, number, parity, skip_id=None)
        cursor = conn.execute(
            "INSERT INTO schedule_slot (period_id, weekday, lesson_no, subject_id,"
            " teacher_id, time_from, time_to, week_parity, room, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (period_id, day, number, subject_id, teacher_id, begins, ends, parity, where, remark),
        )
    return int(cursor.lastrowid)


def _refuse_parity_clash(
    conn: sqlite3.Connection,
    period_id: int,
    weekday: int,
    lesson_no: int,
    parity: str,
    *,
    skip_id: int | None,
) -> None:
    """Одна клетка сетки — один урок.

    Уникальный индекс ловит только точный повтор: «каждую неделю» и «по
    нечётным» — разные значения `week_parity`, но в нечётную неделю это два
    урока в одно время. Отсюда проверка: `every` не уживается ни с чем.
    """
    rivals = ("every", parity) if parity != "every" else ("every", "odd", "even")
    placeholders = ", ".join("?" * len(rivals))
    clash = conn.execute(
        "SELECT s.id, sub.name FROM schedule_slot s"
        " JOIN subject sub ON sub.id = s.subject_id"
        f" WHERE s.period_id = ? AND s.weekday = ? AND s.lesson_no = ?"
        f" AND s.week_parity IN ({placeholders}) AND s.id IS NOT ?",
        (period_id, weekday, lesson_no, *rivals, skip_id),
    ).fetchone()
    if clash is not None:
        raise Conflict(
            f"В {WEEKDAY_NAMES[weekday - 1]}, урок {lesson_no}, уже стоит"
            f" «{clash['name']}»."
        )


def update_slot(
    conn: sqlite3.Connection,
    slot_id: int,
    weekday: int,
    lesson_no: int,
    subject_id: int,
    *,
    teacher_id: int | None = None,
    time_from: str | None = None,
    time_to: str | None = None,
    week_parity: str = "every",
    room: str | None = None,
    note: str | None = None,
) -> None:
    day = clean_weekday(weekday)
    number = clean_lesson_no(lesson_no)
    parity = clean_week_parity(week_parity)
    begins = clean_optional_time(time_from, field="Начало урока")
    ends = clean_optional_time(time_to, field="Конец урока")
    where = clean_optional_text(room, field="Кабинет", max_length=ROOM_MAX)
    remark = clean_optional_text(note, field="Заметка", max_length=NOTE_MAX)

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT period_id FROM schedule_slot WHERE id = ?", (slot_id,)
        ).fetchone()
        if row is None:
            raise NotFound("Такого урока в расписании нет.")
        _refuse_parity_clash(conn, row["period_id"], day, number, parity, skip_id=slot_id)
        conn.execute(
            "UPDATE schedule_slot SET weekday = ?, lesson_no = ?, subject_id = ?,"
            " teacher_id = ?, time_from = ?, time_to = ?, week_parity = ?, room = ?,"
            " note = ? WHERE id = ?",
            (day, number, subject_id, teacher_id, begins, ends, parity, where, remark, slot_id),
        )


def list_slots(conn: sqlite3.Connection, period_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT s.*, sub.name AS subject_name, t.full_name AS teacher_name"
            " FROM schedule_slot s"
            " JOIN subject sub ON sub.id = s.subject_id"
            " LEFT JOIN teacher t ON t.id = s.teacher_id"
            " WHERE s.period_id = ? ORDER BY s.weekday, s.lesson_no",
            (period_id,),
        )
    )


def cancel_lesson(
    conn: sqlite3.Connection, child_id: int, slot_id: int, day: str | date, note: str | None = None
) -> int:
    return _add_override(conn, child_id, "cancelled", day, slot_id=slot_id, note=note)


def move_lesson(
    conn: sqlite3.Connection,
    child_id: int,
    slot_id: int,
    day: str | date,
    *,
    new_date: str | date | None = None,
    new_lesson_no: int | None = None,
    new_time_from: str | None = None,
    new_time_to: str | None = None,
    new_room: str | None = None,
    note: str | None = None,
) -> int:
    """Перенос. Пустой `new_date` — перенос внутри того же дня.

    Хотя бы что-то должно измениться: перенос, ничего не меняющий, отменял бы
    урок в исходном дне и добавлял его туда же — на экране это выглядит как
    пропавший урок.
    """
    if new_date is None and new_lesson_no is None and new_time_from is None:
        raise Invalid("Укажите, куда переносится урок: дату, номер или время.")
    return _add_override(
        conn,
        child_id,
        "moved",
        day,
        slot_id=slot_id,
        new_date=new_date,
        new_lesson_no=new_lesson_no,
        new_time_from=new_time_from,
        new_time_to=new_time_to,
        new_room=new_room,
        note=note,
    )


def add_lesson(
    conn: sqlite3.Connection,
    child_id: int,
    day: str | date,
    *,
    new_subject_id: int,
    new_lesson_no: int,
    new_teacher_id: int | None = None,
    new_time_from: str | None = None,
    new_time_to: str | None = None,
    new_room: str | None = None,
    note: str | None = None,
) -> int:
    """Разовый урок, которого нет в сетке: консультация, замена целым предметом."""
    return _add_override(
        conn,
        child_id,
        "added",
        day,
        new_subject_id=new_subject_id,
        new_lesson_no=new_lesson_no,
        new_teacher_id=new_teacher_id,
        new_time_from=new_time_from,
        new_time_to=new_time_to,
        new_room=new_room,
        note=note,
    )


def _add_override(
    conn: sqlite3.Connection,
    child_id: int,
    action: str,
    day: str | date,
    *,
    slot_id: int | None = None,
    new_date: str | date | None = None,
    new_lesson_no: int | None = None,
    new_subject_id: int | None = None,
    new_teacher_id: int | None = None,
    new_time_from: str | None = None,
    new_time_to: str | None = None,
    new_room: str | None = None,
    note: str | None = None,
) -> int:
    if slot_id is not None and not conn.execute(
        "SELECT 1 FROM schedule_slot WHERE id = ?", (slot_id,)
    ).fetchone():
        raise NotFound("Такого урока в расписании нет.")

    cursor = conn.execute(
        "INSERT INTO schedule_override (child_id, date, slot_id, action, new_date,"
        " new_lesson_no, new_time_from, new_time_to, new_subject_id, new_teacher_id,"
        " new_room, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            child_id,
            clean_date(day, field="Дата"),
            slot_id,
            action,
            clean_date(new_date, field="Новая дата") if new_date else None,
            clean_lesson_no(new_lesson_no) if new_lesson_no is not None else None,
            clean_optional_time(new_time_from, field="Начало урока"),
            clean_optional_time(new_time_to, field="Конец урока"),
            new_subject_id,
            new_teacher_id,
            clean_optional_text(new_room, field="Кабинет", max_length=ROOM_MAX),
            clean_optional_text(note, field="Заметка", max_length=NOTE_MAX),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def list_overrides(
    conn: sqlite3.Connection, child_id: int, since: str | date, until: str | date
) -> list[sqlite3.Row]:
    """Замены, касающиеся отрезка дат: и по исходному дню, и по дню переноса."""
    begins = clean_date(since, field="Начало отрезка")
    ends = clean_date(until, field="Конец отрезка")
    return list(
        conn.execute(
            "SELECT o.*, sub.name AS new_subject_name, t.full_name AS new_teacher_name"
            " FROM schedule_override o"
            " LEFT JOIN subject sub ON sub.id = o.new_subject_id"
            " LEFT JOIN teacher t ON t.id = o.new_teacher_id"
            " WHERE o.child_id = ?"
            " AND ((o.date BETWEEN ? AND ?) OR (o.new_date BETWEEN ? AND ?))"
            " ORDER BY o.date, o.id",
            (child_id, begins, ends, begins, ends),
        )
    )


def day_schedule(
    conn: sqlite3.Connection, child_id: int, day: date, *, with_cancelled: bool = True
) -> list[Lesson]:
    """Уроки этого дня: сетка периода, чётность недели и разовые замены.

    Отменённый урок по умолчанию остаётся в списке помеченным, а не исчезает:
    ребёнку важно знать, что урок был в расписании и его сняли, — иначе день
    молча отличается от того, что он помнит.
    """
    period = period_on(conn, child_id, day)
    stamp = day.isoformat()
    overrides = list(
        conn.execute(
            "SELECT o.*, sub.name AS new_subject_name, t.full_name AS new_teacher_name"
            " FROM schedule_override o"
            " LEFT JOIN subject sub ON sub.id = o.new_subject_id"
            " LEFT JOIN teacher t ON t.id = o.new_teacher_id"
            " WHERE o.child_id = ? AND (o.date = ? OR o.new_date = ?)",
            (child_id, stamp, stamp),
        )
    )
    touched = {row["slot_id"]: row for row in overrides if row["date"] == stamp and row["slot_id"]}

    lessons: list[Lesson] = []
    if period is not None:
        parity = parity_on(date.fromisoformat(period["parity_anchor_date"]), day)
        grid = conn.execute(
            "SELECT s.*, sub.name AS subject_name, t.full_name AS teacher_name"
            " FROM schedule_slot s"
            " JOIN subject sub ON sub.id = s.subject_id"
            " LEFT JOIN teacher t ON t.id = s.teacher_id"
            " WHERE s.period_id = ? AND s.weekday = ? AND s.week_parity IN ('every', ?)",
            (period["id"], day.isoweekday(), parity),
        )
        for slot in grid:
            change = touched.get(slot["id"])
            if change is None:
                lessons.append(_lesson_from_slot(slot, "normal"))
                continue
            if change["action"] == "cancelled":
                if with_cancelled:
                    lessons.append(_lesson_from_slot(slot, "cancelled", change["note"]))
                continue
            # Перенос: в исходном дне урок либо помечен ушедшим, либо стоит на
            # новом месте того же дня — «new_date пуст» и значит «здесь же».
            if change["new_date"] in (None, stamp):
                lessons.append(_moved_lesson(slot, change, "normal"))
            elif with_cancelled:
                lessons.append(_lesson_from_slot(slot, "moved-out", change["note"]))

    for change in overrides:
        if change["action"] == "added" and change["date"] == stamp:
            lessons.append(_added_lesson(change))
        elif (
            change["action"] == "moved"
            and change["new_date"] == stamp
            and change["date"] != stamp
        ):
            slot = conn.execute(
                "SELECT s.*, sub.name AS subject_name, t.full_name AS teacher_name"
                " FROM schedule_slot s"
                " JOIN subject sub ON sub.id = s.subject_id"
                " LEFT JOIN teacher t ON t.id = s.teacher_id"
                " WHERE s.id = ?",
                (change["slot_id"],),
            ).fetchone()
            if slot is not None:
                lessons.append(_moved_lesson(slot, change, "moved-in"))

    lessons.sort(key=lambda lesson: (lesson.lesson_no, lesson.time_from or ""))
    return lessons


def _lesson_from_slot(slot: sqlite3.Row, status: str, note: str | None = None) -> Lesson:
    return Lesson(
        lesson_no=slot["lesson_no"],
        subject_id=slot["subject_id"],
        subject_name=slot["subject_name"],
        teacher_name=slot["teacher_name"],
        time_from=slot["time_from"],
        time_to=slot["time_to"],
        room=slot["room"],
        note=note or slot["note"],
        status=status,
        slot_id=slot["id"],
    )


def _moved_lesson(slot: sqlite3.Row, change: sqlite3.Row, status: str) -> Lesson:
    """Перенесённый урок: что задано заменой, то и берётся, остальное — из слота."""
    return Lesson(
        lesson_no=change["new_lesson_no"] if change["new_lesson_no"] is not None else slot["lesson_no"],
        subject_id=change["new_subject_id"] or slot["subject_id"],
        subject_name=change["new_subject_name"] or slot["subject_name"],
        teacher_name=change["new_teacher_name"] or slot["teacher_name"],
        time_from=change["new_time_from"] or slot["time_from"],
        time_to=change["new_time_to"] or slot["time_to"],
        room=change["new_room"] or slot["room"],
        note=change["note"],
        status=status,
        slot_id=slot["id"],
    )


def _added_lesson(change: sqlite3.Row) -> Lesson:
    return Lesson(
        lesson_no=change["new_lesson_no"],
        subject_id=change["new_subject_id"],
        subject_name=change["new_subject_name"],
        teacher_name=change["new_teacher_name"],
        time_from=change["new_time_from"],
        time_to=change["new_time_to"],
        room=change["new_room"],
        note=change["note"],
        status="added",
        slot_id=None,
    )


def week_schedule(
    conn: sqlite3.Connection, child_id: int, any_day: date
) -> list[tuple[date, list[Lesson]]]:
    """Неделя, в которую попал день: понедельник — воскресенье.

    Возвращаются все семь дней, включая пустые: сетка недели без пустых дней
    перестаёт быть сеткой, а «в субботу уроков нет» — тоже ответ.
    """
    monday = monday_of(any_day)
    return [
        (monday + timedelta(days=shift), day_schedule(conn, child_id, monday + timedelta(days=shift)))
        for shift in range(7)
    ]
