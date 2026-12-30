"""Расписание: периоды действия, сетка «день × урок», разовые замены.

Календарь сюда приходит аргументом — ни одна функция не читает часы сама,
иначе «что сегодня» проверялось бы только сегодняшним днём.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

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

PERIOD_KINDS = ("study", "holiday")
PARITY_NAMES = {"every": "каждую неделю", "odd": "нечётные недели", "even": "чётные недели"}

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
    """`normal` | `moved` | `moved-in` | `moved-out` | `cancelled` | `added`

    `moved` — перенос внутри того же дня (другой урок, другое время);
    `moved-in` — урок пришёл из другого дня, `moved-out` — ушёл в другой.
    """

    slot_id: int | None = None

    origin_date: str | None = None
    """День, к которому урок привязан в сетке, если он не тот, в котором показан.

    Метка («контрольная», «принести альбом») висит на паре «дата + урок» из
    сетки. При переносе на другой день урок появляется там, а метка оставалась
    на исходной дате — контрольная пропадала с экрана ровно в тот день, когда
    её пишут.
    """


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
    kind: str = "study",
) -> int:
    """Период действия расписания: четверть, полугодие, «до конца года».

    Якорь чётности по умолчанию — первый день периода: у большинства школ
    первая учебная неделя и есть нечётная.

    `kind='holiday'` — каникулы: период есть, сетки в нём нет и быть не должно.
    Это единственный способ сказать «уроков нет, потому что каникулы»: день, не
    накрытый ни одним периодом, означает только незаполненное расписание.
    """
    fields = _period_fields(name, date_from, date_to, parity_anchor_date, kind)
    # Проверка и запись — одной транзакцией, и она сразу берёт запись
    # (`BEGIN IMMEDIATE`): у обычной SQLite не блокирует читателя, и два
    # одновременных запроса оба видят «пересечений нет», после чего оба пишут.
    # Ограничением схемы пересечение диапазонов не выразить, поэтому больше
    # его никто не поймает. Проверки ввода — до блокировки, чтобы не держать
    # её ради разбора формы.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        return _insert_period(conn, child_id, fields)


def _period_fields(
    name: str,
    date_from: str | date,
    date_to: str | date,
    parity_anchor_date: str | date | None,
    kind: str,
) -> tuple[str, str, str, str, str]:
    """Проверенные поля периода: (название, начало, конец, якорь, вид)."""
    if kind not in PERIOD_KINDS:
        raise Invalid("Период бывает учебным или каникулярным.")
    begins = clean_date(date_from, field="Начало периода")
    ends = clean_date(date_to, field="Конец периода")
    if begins > ends:
        raise Invalid("Период заканчивается раньше, чем начинается.")
    anchor = clean_date(parity_anchor_date or begins, field="Точка отсчёта чётности")
    title = clean_text(name, field="Название периода", max_length=PERIOD_NAME_MAX)
    return title, begins, ends, anchor, kind


def _insert_period(
    conn: sqlite3.Connection, child_id: int, fields: tuple[str, str, str, str, str]
) -> int:
    """Записать период внутри уже взятой `BEGIN IMMEDIATE`."""
    title, begins, ends, anchor, kind = fields
    _refuse_overlap(conn, child_id, begins, ends, skip_id=None)
    cursor = conn.execute(
        "INSERT INTO schedule_period (child_id, name, date_from, date_to,"
        " parity_anchor_date, kind) VALUES (?, ?, ?, ?, ?, ?)",
        (child_id, title, begins, ends, anchor, kind),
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
    kind: str = "study",
) -> None:
    begins = clean_date(date_from, field="Начало периода")
    ends = clean_date(date_to, field="Конец периода")
    if begins > ends:
        raise Invalid("Период заканчивается раньше, чем начинается.")
    if kind not in PERIOD_KINDS:
        raise Invalid("Период бывает учебным или каникулярным.")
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
        # Границы и точка чётности задают, какие даты для уроков этого периода
        # вообще возможны: сдвиг делает часть уже заведённых отмен и переносов
        # невозможной, а исчезали они молча.
        moved = {
            "date_from": begins,
            "date_to": ends,
            "parity_anchor_date": anchor,
        }
        slots = list_slots(conn, period_id)
        if kind == "holiday" and slots:
            lessons = ", ".join(
                f"{WEEKDAY_NAMES[slot['weekday'] - 1]}, №{slot['lesson_no']} {slot['subject_name']}"
                for slot in slots
            )
            raise Conflict(f"В сетке периода остаются уроки: {lessons}. Перед сменой на каникулы уберите их.")
        for slot in slots:
            _refuse_stranded_changes(
                conn,
                slot["id"],
                weekday=slot["weekday"],
                parity=slot["week_parity"],
                period=moved,
            )
        conn.execute(
            "UPDATE schedule_period SET name = ?, date_from = ?, date_to = ?,"
            " parity_anchor_date = ?, kind = ? WHERE id = ?",
            (title, begins, ends, anchor, kind, period_id),
        )
        refuse_schedule_conflicts(conn, row["child_id"])


def copy_period(
    conn: sqlite3.Connection,
    period_id: int,
    name: str,
    date_from: str | date,
    date_to: str | date,
    parity_anchor_date: str | date | None = None,
) -> int:
    """Новый период на основе этого: та же сетка, свои даты. Старый не меняется.

    При смене четверти обычно меняется два-три урока, а сетку приходилось
    вбивать заново — три десятка строк. Править старый период вместо этого
    нельзя: он держит историю и уже заведённые отмены.

    Копируется ТОЛЬКО базовая сетка. Разовые отмены, переносы и контрольные
    привязаны к конкретным датам прошлой четверти и в новой не значат ничего.

    Предметы сопоставляются по названию с предметами текущего учебного года:
    после перехода на новый год прошлогодняя «Математика» — это другая строка,
    и сетка, скопированная как есть, ссылалась бы на неё.

    Не нашлось предмета — копия не делается вовсе, а отказ называет, каких.
    Прежде такой слот молча сохранял ссылку на прошлогоднюю запись: новая
    четверть жила на предмете, которого нет ни в одном рабочем списке.
    """
    from app.profile.store import list_subjects

    # Чтение исходной сетки и запись копии — под одной блокировкой: правка
    # другого запроса не должна менять источник между этими действиями.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        source = conn.execute(
            "SELECT * FROM schedule_period WHERE id = ?", (period_id,)
        ).fetchone()
        if source is None:
            raise NotFound("Такого периода нет.")

        child_id = source["child_id"]
        current = {row["name"]: row["id"] for row in list_subjects(conn, child_id)}
        slots = list_slots(conn, period_id)
        if source["kind"] == "holiday" and slots:
            raise Conflict("У каникулярного периода остались уроки в сетке. Сначала исправьте период.")
        missing = sorted({slot["subject_name"] for slot in slots} - current.keys())
        if missing:
            raise Conflict(
                "В текущем учебном году у ученика нет предметов: "
                + ", ".join(missing)
                + ". Заведите их в настройках ученика и скопируйте сетку снова —"
                " иначе новая четверть ссылалась бы на прошлогодние записи."
            )

        fields = _period_fields(name, date_from, date_to, parity_anchor_date, source["kind"])
        fresh = _insert_period(conn, child_id, fields)
        for slot in slots:
            conn.execute(
                "INSERT INTO schedule_slot (period_id, weekday, lesson_no, subject_id,"
                " teacher_id, time_from, time_to, week_parity, room, note)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fresh,
                    slot["weekday"],
                    slot["lesson_no"],
                    current[slot["subject_name"]],
                    slot["teacher_id"],
                    slot["time_from"],
                    slot["time_to"],
                    slot["week_parity"],
                    slot["room"],
                    slot["note"],
                ),
            )
        refuse_schedule_conflicts(conn, child_id)
    return fresh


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
    _validate_times(begins, ends)
    where = clean_optional_text(room, field="Кабинет", max_length=ROOM_MAX)
    remark = clean_optional_text(note, field="Заметка", max_length=NOTE_MAX)

    # Как и у периодов: пару «every против odd» ловит только эта проверка,
    # уникальный индекс её не видит — значит она обязана идти под той же
    # блокировкой, что и вставка.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        holiday = conn.execute(
            "SELECT kind, child_id FROM schedule_period WHERE id = ?", (period_id,)
        ).fetchone()
        if holiday is None:
            raise NotFound("Такого периода нет.")
        if holiday["kind"] == "holiday":
            raise Invalid("Это каникулы — сетки уроков в них не бывает.")
        _require_schedule_subject(conn, holiday["child_id"], subject_id)
        _refuse_parity_clash(conn, period_id, day, number, parity, skip_id=None)
        cursor = conn.execute(
            "INSERT INTO schedule_slot (period_id, weekday, lesson_no, subject_id,"
            " teacher_id, time_from, time_to, week_parity, room, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (period_id, day, number, subject_id, teacher_id, begins, ends, parity, where, remark),
        )
        refuse_schedule_conflicts(conn, holiday["child_id"])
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
    _validate_times(begins, ends)
    where = clean_optional_text(room, field="Кабинет", max_length=ROOM_MAX)
    remark = clean_optional_text(note, field="Заметка", max_length=NOTE_MAX)

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT s.period_id, p.child_id, s.time_from, s.time_to FROM schedule_slot s"
            " JOIN schedule_period p ON p.id = s.period_id WHERE s.id = ?", (slot_id,)
        ).fetchone()
        if row is None:
            raise NotFound("Такого урока в расписании нет.")
        _require_schedule_subject(conn, row["child_id"], subject_id)
        _refuse_parity_clash(conn, row["period_id"], day, number, parity, skip_id=slot_id)
        _refuse_stranded_changes(conn, slot_id, weekday=day, parity=parity)
        if (row["time_from"], row["time_to"]) != (begins, ends):
            for change in conn.execute(
                "SELECT date, new_time_from, new_time_to FROM schedule_override"
                " WHERE slot_id = ? AND action = 'moved' AND new_time_to IS NOT NULL", (slot_id,),
            ):
                if change["new_time_to"] <= (change["new_time_from"] or begins or ""):
                    raise Conflict(f"Новое время урока пересекается с окончанием переноса от {change['date']}.")
        conn.execute(
            "UPDATE schedule_slot SET weekday = ?, lesson_no = ?, subject_id = ?,"
            " teacher_id = ?, time_from = ?, time_to = ?, week_parity = ?, room = ?,"
            " note = ? WHERE id = ?",
            (day, number, subject_id, teacher_id, begins, ends, parity, where, remark, slot_id),
        )
        refuse_schedule_conflicts(conn, row["child_id"])


# Учитель урока: свой, если задан у слота, иначе учитель предмета. Так это и
# описано в спецификации («учитель слота перекрывает учителя предмета»), но
# запросы соединялись только со `slot.teacher_id`: у обычного урока, где
# override не задан, преподаватель терялся — пока родитель не продублирует его
# в каждой клетке сетки.
_TEACHER_JOIN = (
    " LEFT JOIN teacher t ON t.id = COALESCE(s.teacher_id, sub.teacher_id)"
)


def _refuse_stranded_changes(
    conn: sqlite3.Connection,
    slot_id: int,
    *,
    weekday: int,
    parity: str,
    period: sqlite3.Row | None = None,
) -> None:
    """Правка сетки не должна молча осиротить уже заведённые исключения.

    Отмена и перенос ссылаются на конкретный слот и на конкретную дату. Смена
    дня недели или чётности делает эту пару невозможной: замена остаётся в
    базе, ни на что не влияет и на экране не видна вовсе — а родитель уверен,
    что урок отменён. Ловится только здесь: `_refuse_impossible` проверяет
    ввод новой замены, а не старые.
    """
    if period is None:
        period = conn.execute(
            "SELECT p.* FROM schedule_period p JOIN schedule_slot s ON s.period_id = p.id"
            " WHERE s.id = ?",
            (slot_id,),
        ).fetchone()
    if period is None:  # pragma: no cover — слот без периода схема не допускает
        return

    anchor = date.fromisoformat(period["parity_anchor_date"])
    stranded = []
    for row in conn.execute(
        "SELECT date FROM schedule_override WHERE slot_id = ?"
        " UNION ALL SELECT date FROM lesson_mark WHERE slot_id = ?",
        (slot_id, slot_id),
    ):
        when = date.fromisoformat(row["date"])
        fits = (
            period["date_from"] <= row["date"] <= period["date_to"]
            and when.isoweekday() == weekday
            and parity in ("every", parity_on(anchor, when))
        )
        if not fits and row["date"] not in stranded:
            stranded.append(row["date"])
    if stranded:
        raise Conflict(
            "На этом уроке есть отмены, переносы или метки — они привязаны к"
            f" датам {', '.join(sorted(stranded))} и после правки повиснут ни на"
            " чём. Сначала удалите их."
        )


def list_slots(conn: sqlite3.Connection, period_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT s.*, sub.name AS subject_name, sub.year AS subject_year, t.full_name AS teacher_name"
            " FROM schedule_slot s"
            " JOIN subject sub ON sub.id = s.subject_id"
            + _TEACHER_JOIN
            + " WHERE s.period_id = ? ORDER BY s.weekday, s.lesson_no",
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
    пропавший урок. Другой кабинет или конец урока — тоже изменение: форма
    принимает кабинет, а перенос только с ним отвергался как пустой.
    """
    new_date = new_date or None
    new_time_from = new_time_from or None
    new_time_to = new_time_to or None
    new_room = (new_room or "").strip() or None
    if (
        new_date is None
        and new_lesson_no is None
        and new_time_from is None
        and new_time_to is None
        and new_room is None
    ):
        raise Invalid("Укажите, куда переносится урок: дату, номер, время или кабинет.")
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
    when = clean_date(day, field="Дата")
    target_day = clean_date(new_date, field="Новая дата") if new_date else None
    number = clean_lesson_no(new_lesson_no) if new_lesson_no is not None else None
    begins = clean_optional_time(new_time_from, field="Начало урока")
    ends = clean_optional_time(new_time_to, field="Конец урока")
    # Проверка и запись — под одной блокировкой: занятость места назначения,
    # как и пересечение периодов, ограничением схемы не выразить, и два
    # одновременных переноса оба увидели бы свободную клетку.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        slot = _refuse_impossible(conn, child_id, when, slot_id, new_subject_id)
        if slot is not None and action == "moved":
            _validate_times(*_moved_times(slot["time_from"], slot["time_to"], begins, ends))
        else:
            _validate_times(begins, ends)
        if action in ("moved", "added"):
            # Перенос без нового номера встаёт под номером своего слота
            # (`_moved_lesson`) — его и проверяем. Прежде проверка получала
            # `None` и молчала: перенос с 7 на 14 сентября без номера ставил в
            # 14-е второй урок с тем же номером.
            landing = number
            if landing is None and slot is not None:
                landing = slot["lesson_no"]
            _refuse_occupied(
                conn,
                child_id,
                target_day or when,
                landing,
                moving=slot_id,
                origin_day=when,
            )
        cursor = conn.execute(
            "INSERT INTO schedule_override (child_id, date, slot_id, action, new_date,"
            " new_lesson_no, new_time_from, new_time_to, new_subject_id, new_teacher_id,"
            " new_room, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                child_id,
                when,
                slot_id,
                action,
                target_day,
                number,
                begins,
                ends,
                new_subject_id,
                new_teacher_id,
                clean_optional_text(new_room, field="Кабинет", max_length=ROOM_MAX),
                clean_optional_text(note, field="Заметка", max_length=NOTE_MAX),
            ),
        )
    return int(cursor.lastrowid)


def refuse_schedule_conflicts(conn: sqlite3.Connection, child_id: int, *, extra_dates=()) -> None:
    """Проверить итог дня после изменения сетки или удаления исключения.

    Пересечения базовых слотов проверяются отдельно; дополнительные конфликты
    возможны только на датах исключений. Вызывается внутри транзакции записи.
    """
    dates = set(extra_dates)
    for row in conn.execute(
        "SELECT date, new_date FROM schedule_override WHERE child_id = ?", (child_id,)
    ):
        dates.add(row["date"])
        if row["new_date"]:
            dates.add(row["new_date"])
    for stamp in sorted(dates):
        occupied = {}
        for lesson in day_schedule(conn, child_id, date.fromisoformat(stamp), with_cancelled=False):
            if lesson.lesson_no in occupied:
                raise Conflict(f"{stamp}, урок {lesson.lesson_no}: конфликт «{occupied[lesson.lesson_no]}» и «{lesson.subject_name}».")
            occupied[lesson.lesson_no] = lesson.subject_name


def _refuse_occupied(
    conn: sqlite3.Connection,
    child_id: int,
    day: str,
    lesson_no: int | None,
    *,
    moving: int | None,
    origin_day: str,
) -> None:
    """Место назначения должно быть свободно.

    Проверялось только то, что исходный урок в этот день есть; занят ли тот
    урок, НА который переносят, не смотрел никто — воспроизведён перенос
    первого урока на второй при уже стоящем втором: в дне оказывалось два
    урока №2. Уникальный индекс здесь не помогает: в `schedule_override`
    это разные строки, а сетка и замены складываются только при чтении дня.

    Из проверки исключается ровно ОДНО занятие — то самое, которое переносят:
    его слот и его дата. Прежде сравнивался только идентификатор слота, и это
    давало два промаха. При добавлении разового урока `moving` равен `None`, а
    `slot_id` у всех разовых уроков тоже `None` — под исключение попадали они
    все, и два добавления на один и тот же урок проходили. А при переносе на
    другую дату исключалось обычное повторение того же слота в дне назначения:
    перенос еженедельного урока с 7 на 14 сентября ставил в 14-е второй урок №1.
    """
    if lesson_no is None:
        return
    occupied = [
        lesson
        for lesson in day_schedule(conn, child_id, date.fromisoformat(day), with_cancelled=False)
        if lesson.lesson_no == lesson_no
        and not (
            moving is not None
            and lesson.slot_id == moving
            and (lesson.origin_date or day) == origin_day
        )
    ]
    if occupied:
        raise Conflict(
            f"{day}, урок {lesson_no} уже занят — там «{occupied[0].subject_name}»."
        )


def _require_schedule_subject(conn: sqlite3.Connection, child_id: int, subject_id: int) -> None:
    if not conn.execute(
        "SELECT 1 FROM subject WHERE id = ? AND child_id = ?", (subject_id, child_id)
    ).fetchone():
        raise Invalid("Этот предмет относится к другому ученику.")


def _refuse_impossible(
    conn: sqlite3.Connection,
    child_id: int,
    when: str,
    slot_id: int | None,
    new_subject_id: int | None,
) -> sqlite3.Row | None:
    """Замена должна касаться урока, который в этот день у этого ребёнка есть.

    Уникальный индекс ловит только точный дубль, а всё остальное проходило:
    родитель отменял урок понедельника, указав вторник, — запись сохранялась
    «успешно», а в расписании не менялось ничего. Перепутанный в форме ребёнок
    давал замену, ссылающуюся на чужой слот, и `day_schedule` показывала чужой
    перенесённый урок в своём дне.
    """
    if new_subject_id is not None:
        _require_schedule_subject(conn, child_id, new_subject_id)
    if slot_id is None:
        return None

    slot = conn.execute(
        "SELECT s.weekday, s.week_parity, s.lesson_no, s.time_from, s.time_to,"
        " p.child_id, p.date_from, p.date_to, p.parity_anchor_date, p.kind"
        " FROM schedule_slot s JOIN schedule_period p ON p.id = s.period_id"
        " WHERE s.id = ?",
        (slot_id,),
    ).fetchone()
    if slot is None or slot["child_id"] != child_id:
        raise NotFound("Такого урока в расписании нет.")
    if slot["kind"] == "holiday":
        raise Invalid("Это каникулы — обычных уроков в сетке нет.")

    day = date.fromisoformat(when)
    if not slot["date_from"] <= when <= slot["date_to"]:
        raise Invalid(
            f"{when} — вне срока действия этого расписания"
            f" ({slot['date_from']} — {slot['date_to']})."
        )
    if slot["weekday"] != day.isoweekday():
        raise Invalid(
            f"Этот урок стоит в {WEEKDAY_NAMES[slot['weekday'] - 1]},"
            f" а {when} — {WEEKDAY_NAMES[day.isoweekday() - 1]}."
        )
    parity = parity_on(date.fromisoformat(slot["parity_anchor_date"]), day)
    if slot["week_parity"] not in ("every", parity):
        raise Invalid(f"На неделе с {when} этого урока в расписании нет — другая чётность.")
    return slot


def list_overrides(
    conn: sqlite3.Connection, child_id: int, since: str | date, until: str | date
) -> list[sqlite3.Row]:
    """Замены, касающиеся отрезка дат: и по исходному дню, и по дню переноса."""
    begins = clean_date(since, field="Начало отрезка")
    ends = clean_date(until, field="Конец отрезка")
    return list(
        conn.execute(
            "SELECT o.*, sub.name AS new_subject_name, t.full_name AS new_teacher_name,"
            " old.name AS slot_subject_name, s.lesson_no AS slot_no, s.week_parity AS slot_parity,"
            " s.time_from AS slot_time_from, s.time_to AS slot_time_to, s.room AS slot_room,"
            " p.name AS period_name, p.date_from AS period_from, p.date_to AS period_to"
            " FROM schedule_override o"
            " LEFT JOIN subject sub ON sub.id = o.new_subject_id"
            " LEFT JOIN schedule_slot s ON s.id = o.slot_id"
            " LEFT JOIN subject old ON old.id = s.subject_id"
            " LEFT JOIN schedule_period p ON p.id = s.period_id"
            # Разовый урок наследует учителя предмета так же, как урок сетки.
            " LEFT JOIN teacher t ON t.id = COALESCE(o.new_teacher_id, sub.teacher_id)"
            " WHERE o.child_id = ?"
            " AND ((o.date BETWEEN ? AND ?) OR (o.new_date BETWEEN ? AND ?))"
            " ORDER BY o.date, o.id",
            (child_id, begins, ends, begins, ends),
        )
    )


MARK_KINDS = {"test": "контрольная", "bring": "принести", "note": "заметка"}


def _mark_fields(day: str | date, kind: str, text: str | None) -> tuple[str, str | None]:
    if kind not in MARK_KINDS:
        raise Invalid("Метка бывает трёх видов: контрольная, принести, заметка.")
    return clean_date(day, field="Дата"), clean_optional_text(text, field="Что именно", max_length=NOTE_MAX)


def add_mark(
    conn: sqlite3.Connection,
    child_id: int,
    day: str | date,
    kind: str,
    *,
    slot_id: int | None = None,
    text: str | None = None,
    moment: datetime,
) -> int:
    """Разовая метка на уроке или на дне: «контрольная», «принести альбом».

    Не заметка слота (`schedule_slot.note`) — та висит на всех неделях сразу, —
    и не замена: разовое «в этот день контрольная» ничего не отменяет и никуда
    не переносит, а выразить его было нечем, кроме отмены с заметкой, что
    неправда.
    """
    when, note = _mark_fields(day, kind, text)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if slot_id is not None:
            _refuse_impossible(conn, child_id, when, slot_id, None)

        cursor = conn.execute(
            "INSERT INTO lesson_mark (child_id, date, slot_id, kind, text, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (child_id, when, slot_id, kind, note, moment.isoformat()),
        )
    return int(cursor.lastrowid)


def update_mark(
    conn: sqlite3.Connection,
    mark_id: int,
    day: str | date,
    kind: str,
    *,
    slot_id: int | None = None,
    text: str | None = None,
) -> None:
    when, note = _mark_fields(day, kind, text)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        mark = conn.execute(
            "SELECT m.child_id, p.id AS plan_id FROM lesson_mark m"
            " LEFT JOIN preparation p ON p.mark_id = m.id WHERE m.id = ?", (mark_id,),
        ).fetchone()
        if mark is None:
            raise NotFound("Такой метки в расписании нет.")
        if mark["plan_id"] is not None and kind != "test":
            raise Conflict("У контрольной уже есть план подготовки. Удалите метку с подтверждением, чтобы убрать план.")
        if slot_id is not None:
            _refuse_impossible(conn, mark["child_id"], when, slot_id, None)
        conn.execute(
            "UPDATE lesson_mark SET date = ?, slot_id = ?, kind = ?, text = ? WHERE id = ?",
            (when, slot_id, kind, note, mark_id),
        )


def list_marks(conn: sqlite3.Connection, child_id: int) -> list[sqlite3.Row]:
    """Метки семьи в родительской сетке, включая те, что относятся ко всему дню."""
    return list(conn.execute(
        "SELECT m.*, s.lesson_no, s.week_parity, sub.name AS subject_name,"
        " p.name AS period_name, p.date_from AS period_from, p.date_to AS period_to,"
        " prep.subject_id AS plan_subject_id, ps.name AS plan_subject_name,"
        " o.action, o.new_date, COALESCE(o.new_subject_id, s.subject_id) AS effective_subject_id"
        " FROM lesson_mark m LEFT JOIN schedule_slot s ON s.id = m.slot_id"
        " LEFT JOIN subject sub ON sub.id = s.subject_id"
        " LEFT JOIN schedule_period p ON p.id = s.period_id"
        " LEFT JOIN schedule_override o ON o.child_id = m.child_id AND o.slot_id = m.slot_id AND o.date = m.date"
        " LEFT JOIN preparation prep ON prep.mark_id = m.id"
        " LEFT JOIN subject ps ON ps.id = prep.subject_id"
        " WHERE m.child_id = ? ORDER BY m.date DESC, m.id",
        (child_id,),
    ))


def marks_index(
    conn: sqlite3.Connection, child_id: int, since: str | date, until: str | date
) -> dict[tuple[str, int | None], list[sqlite3.Row]]:
    """Метки отрезка дней, разложенные по паре «день, урок».

    Индексом, а не запросом на урок: неделя — это тридцать уроков, и тридцать
    запросов ради трёх меток экран не оправдывает.
    """
    index: dict[tuple[str, int | None], list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT * FROM lesson_mark WHERE child_id = ? AND date BETWEEN ? AND ?"
        " ORDER BY id",
        (child_id, clean_date(since, field="Начало отрезка"), clean_date(until, field="Конец отрезка")),
    ):
        index.setdefault((row["date"], row["slot_id"]), []).append(row)
    return index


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
            # Разовый урок наследует учителя предмета так же, как урок сетки.
            " LEFT JOIN teacher t ON t.id = COALESCE(o.new_teacher_id, sub.teacher_id)"
            " WHERE o.child_id = ? AND (o.date = ? OR o.new_date = ?)",
            (child_id, stamp, stamp),
        )
    )
    touched = {row["slot_id"]: row for row in overrides if row["date"] == stamp and row["slot_id"]}

    lessons: list[Lesson] = []
    if period is not None and period["kind"] == "study":
        parity = parity_on(date.fromisoformat(period["parity_anchor_date"]), day)
        grid = conn.execute(
            "SELECT s.*, sub.name AS subject_name, t.full_name AS teacher_name"
            " FROM schedule_slot s"
            " JOIN subject sub ON sub.id = s.subject_id"
            + _TEACHER_JOIN
            + " WHERE s.period_id = ? AND s.weekday = ? AND s.week_parity IN ('every', ?)",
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
            # Статус у него `moved`, а не `normal`: день обязан объяснять, чем
            # он отличается от обычного, а с `normal` перенос на другой урок
            # выглядел как расписание, которое просто такое и есть.
            if change["new_date"] in (None, stamp):
                lessons.append(_moved_lesson(slot, change, "moved"))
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
                + _TEACHER_JOIN
                + " WHERE s.id = ?",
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


def _validate_times(begins: str | None, ends: str | None) -> None:
    if begins and ends and ends <= begins:
        raise Invalid("Окончание урока должно быть позже начала.")


def _moved_times(
    slot_start: str | None, slot_end: str | None, new_start: str | None, new_end: str | None
) -> tuple[str | None, str | None]:
    begins = new_start or slot_start
    if new_end or not new_start or new_start == slot_start:
        return begins, new_end or slot_end
    if slot_start and slot_end and slot_end > slot_start:
        start, end, shifted = (
            datetime.combine(date.min, time.fromisoformat(value))
            for value in (slot_start, slot_end, new_start)
        )
        finish = shifted + (end - start)
        if finish.date() == date.min:
            return begins, finish.strftime("%H:%M")
    return begins, None


def _moved_lesson(slot: sqlite3.Row, change: sqlite3.Row, status: str) -> Lesson:
    """Перенесённый урок с длительностью из сетки, если новое окончание не задано."""
    begins, ends = _moved_times(slot["time_from"], slot["time_to"], change["new_time_from"], change["new_time_to"])
    if begins and ends and ends <= begins:
        ends = None  # прежняя запись могла содержать обратный интервал
    return Lesson(
        origin_date=change["date"],
        lesson_no=change["new_lesson_no"] if change["new_lesson_no"] is not None else slot["lesson_no"],
        subject_id=change["new_subject_id"] or slot["subject_id"],
        subject_name=change["new_subject_name"] or slot["subject_name"],
        teacher_name=change["new_teacher_name"] or slot["teacher_name"],
        time_from=begins,
        time_to=ends,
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
