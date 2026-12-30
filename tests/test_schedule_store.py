from datetime import UTC, date, datetime

import pytest

from app.errors import Conflict, Invalid, NotFound
from app.schedule.store import (
    add_lesson,
    add_period,
    add_slot,
    cancel_lesson,
    day_schedule,
    list_overrides,
    move_lesson,
    parity_on,
    period_on,
    update_period,
    update_slot,
    week_schedule,
)

# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)

# Учебная неделя, по которой собраны тесты: понедельник 7 сентября 2026.
MONDAY = date(2026, 9, 7)
TUESDAY = date(2026, 9, 8)
NEXT_MONDAY = date(2026, 9, 14)


def test_base_slot_cannot_occupy_a_one_off_lesson(school):
    conn, child = school["conn"], school["child_id"]
    add_lesson(conn, child, MONDAY, new_subject_id=school["russian"], new_lesson_no=1)
    with pytest.raises(Conflict, match="2026-09-07.*Русский"):
        add_slot(conn, school["period_id"], 1, 1, school["math"])
    assert len(day_schedule(conn, child, MONDAY, with_cancelled=False)) == 1


def test_copying_a_period_protects_its_source_while_reading(
    school, conn_factory, monkeypatch
):
    import sqlite3

    from app.profile import store as profiles
    from app.schedule.store import copy_period, list_slots

    conn = school["conn"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])
    original = profiles.list_subjects

    def read_subjects(*args, **kwargs):
        with conn_factory() as competing:
            competing.execute("PRAGMA busy_timeout = 0")
            with competing, pytest.raises(sqlite3.OperationalError, match="locked"):
                competing.execute("DELETE FROM schedule_slot WHERE id = ?", (slot,))
        return original(*args, **kwargs)

    monkeypatch.setattr(profiles, "list_subjects", read_subjects)
    fresh = copy_period(conn, school["period_id"], "Октябрь", "2026-10-01", "2026-10-31")
    assert [row["subject_id"] for row in list_slots(conn, fresh)] == [school["math"]]


def test_adding_a_mark_protects_the_validated_lesson(school, conn_factory, monkeypatch):
    import sqlite3

    from app.schedule import store

    conn = school["conn"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])
    original = store._refuse_impossible

    def validate(*args, **kwargs):
        original(*args, **kwargs)
        with conn_factory() as competing:
            competing.execute("PRAGMA busy_timeout = 0")
            with competing, pytest.raises(sqlite3.OperationalError, match="locked"):
                competing.execute("DELETE FROM schedule_slot WHERE id = ?", (slot,))

    monkeypatch.setattr(store, "_refuse_impossible", validate)
    mark = store.add_mark(conn, school["child_id"], MONDAY, "test", slot_id=slot, moment=NOW)
    assert conn.execute("SELECT slot_id FROM lesson_mark WHERE id = ?", (mark,)).fetchone()[0] == slot


def test_a_failed_mark_insert_rolls_back_the_transaction(school):
    import sqlite3

    from app.schedule.store import add_mark

    conn = school["conn"]
    conn.execute(
        "CREATE TEMP TRIGGER refuse_mark BEFORE INSERT ON lesson_mark"
        " BEGIN SELECT RAISE(ABORT, 'test insert failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="test insert failure"):
        add_mark(conn, school["child_id"], MONDAY, "test", moment=NOW)
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM lesson_mark").fetchone()[0] == 0


def test_removing_a_cancellation_cannot_restore_an_occupied_lesson(school):
    from app.deletion import delete_record
    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])
    cancelled = cancel_lesson(conn, child, slot, MONDAY)
    add_lesson(conn, child, MONDAY, new_subject_id=school["russian"], new_lesson_no=1)
    with pytest.raises(Conflict, match="2026-09-07"):
        delete_record(conn, "override", cancelled, NOW)
    assert conn.execute("SELECT 1 FROM schedule_override WHERE id = ?", (cancelled,)).fetchone()
    assert len(day_schedule(conn, child, MONDAY, with_cancelled=False)) == 1


def test_changing_or_copying_grid_keeps_override_dates_consistent(school):
    from app.schedule.store import copy_period
    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 2, school["math"])
    add_lesson(conn, child, MONDAY, new_subject_id=school["russian"], new_lesson_no=1)
    with pytest.raises(Conflict):
        update_slot(conn, slot, 1, 1, school["math"])
    add_lesson(conn, child, "2026-10-05", new_subject_id=school["russian"], new_lesson_no=2)
    with pytest.raises(Conflict):
        copy_period(conn, school["period_id"], "Октябрь", "2026-10-01", "2026-10-31")
    assert len(list(conn.execute("SELECT id FROM schedule_period"))) == 1
    with pytest.raises(Conflict):
        update_period(conn, school["period_id"], "Осень", "2026-09-01", "2026-10-31")
    assert conn.execute("SELECT date_to FROM schedule_period").fetchone()[0] == "2026-09-30"


@pytest.fixture
def school(client, conn_factory):
    """Ребёнок, два предмета и период на сентябрь. Через store, не через формы."""
    from app.profile.store import add_child, add_subject, add_teacher

    with conn_factory() as conn:
        child_id = add_child(conn, "Ученик", grade=5, login="uch51", password="пароль-ученика", now=NOW)
        math = add_subject(conn, child_id, "Математика", 2026)
        russian = add_subject(conn, child_id, "Русский язык", 2026)
        teacher_id = add_teacher(conn, "Пашкова Анна Ивановна", "Пашкова")
        period_id = add_period(
            conn, child_id, "Сентябрь", "2026-09-01", "2026-09-30", "2026-09-07"
        )
        yield {
            "conn": conn,
            "child_id": child_id,
            "math": math,
            "russian": russian,
            "teacher_id": teacher_id,
            "period_id": period_id,
        }


def test_parity_counts_from_anchor_not_iso_week():
    anchor = date(2026, 9, 7)
    assert parity_on(anchor, date(2026, 9, 7)) == "odd"
    assert parity_on(anchor, date(2026, 9, 13)) == "odd", "воскресенье той же недели"
    assert parity_on(anchor, date(2026, 9, 14)) == "even"
    # Якорь посреди недели не сдвигает границу чётности на среду.
    assert parity_on(date(2026, 9, 9), date(2026, 9, 7)) == "odd"


def test_day_schedule_returns_grid_sorted_by_lesson(school):
    conn, period = school["conn"], school["period_id"]
    add_slot(conn, period, weekday=1, lesson_no=2, subject_id=school["russian"])
    add_slot(
        conn,
        period,
        weekday=1,
        lesson_no=1,
        subject_id=school["math"],
        teacher_id=school["teacher_id"],
        time_from="08:30",
        time_to="09:15",
        room="214",
    )

    lessons = day_schedule(conn, school["child_id"], MONDAY)

    assert [lesson.lesson_no for lesson in lessons] == [1, 2]
    assert lessons[0].subject_name == "Математика"
    assert lessons[0].teacher_name == "Пашкова Анна Ивановна"
    assert lessons[0].time_from == "08:30"
    assert lessons[0].room == "214"
    assert lessons[0].status == "normal"


def test_day_outside_any_period_is_empty(school):
    add_slot(school["conn"], school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])

    assert day_schedule(school["conn"], school["child_id"], date(2026, 10, 5)) == []


def test_odd_and_even_slots_alternate_by_week(school):
    conn, period = school["conn"], school["period_id"]
    add_slot(conn, period, weekday=1, lesson_no=1, subject_id=school["math"], week_parity="odd")
    add_slot(conn, period, weekday=1, lesson_no=1, subject_id=school["russian"], week_parity="even")

    first = day_schedule(conn, school["child_id"], MONDAY)
    second = day_schedule(conn, school["child_id"], NEXT_MONDAY)

    assert [lesson.subject_name for lesson in first] == ["Математика"]
    assert [lesson.subject_name for lesson in second] == ["Русский язык"]


def test_every_week_slot_refuses_to_share_a_cell_with_parity_slot(school):
    conn, period = school["conn"], school["period_id"]
    add_slot(conn, period, weekday=1, lesson_no=1, subject_id=school["math"])

    # Уникальный индекс этого не ловит: значения week_parity разные.
    with pytest.raises(Conflict, match="понедельник"):
        add_slot(
            conn, period, weekday=1, lesson_no=1, subject_id=school["russian"], week_parity="odd"
        )


def test_slot_can_be_moved_to_a_free_cell(school):
    conn, period = school["conn"], school["period_id"]
    slot_id = add_slot(conn, period, weekday=1, lesson_no=1, subject_id=school["math"])

    update_slot(conn, slot_id, weekday=2, lesson_no=3, subject_id=school["math"])

    assert day_schedule(conn, school["child_id"], MONDAY) == []
    assert [lesson.lesson_no for lesson in day_schedule(conn, school["child_id"], TUESDAY)] == [3]


def test_cancelled_lesson_stays_visible_but_marked(school):
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])
    cancel_lesson(conn, school["child_id"], slot_id, MONDAY, note="учитель заболел")

    [lesson] = day_schedule(conn, school["child_id"], MONDAY)
    assert lesson.status == "cancelled"
    assert lesson.note == "учитель заболел"
    # Ребёнку, который смотрит «что взять с собой», отменённое не нужно.
    assert day_schedule(conn, school["child_id"], MONDAY, with_cancelled=False) == []


def test_cancelling_touches_only_the_named_day(school):
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])
    cancel_lesson(conn, school["child_id"], slot_id, MONDAY)

    [lesson] = day_schedule(conn, school["child_id"], NEXT_MONDAY)
    assert lesson.status == "normal"


def test_moved_lesson_leaves_one_day_and_appears_in_another(school):
    conn = school["conn"]
    slot_id = add_slot(
        conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"], room="214"
    )
    move_lesson(
        conn,
        school["child_id"],
        slot_id,
        MONDAY,
        new_date=TUESDAY,
        new_lesson_no=4,
        new_room="301",
    )

    [gone] = day_schedule(conn, school["child_id"], MONDAY)
    assert gone.status == "moved-out"

    [arrived] = day_schedule(conn, school["child_id"], TUESDAY)
    assert arrived.status == "moved-in"
    assert arrived.lesson_no == 4
    assert arrived.room == "301", "заданное заменой перекрывает слот"
    assert arrived.subject_name == "Математика", "незаданное берётся из слота"


def test_lesson_moved_within_the_same_day_does_not_duplicate(school):
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])
    move_lesson(conn, school["child_id"], slot_id, MONDAY, new_lesson_no=5)

    lessons = day_schedule(conn, school["child_id"], MONDAY)
    assert len(lessons) == 1
    assert lessons[0].lesson_no == 5


def test_move_that_moves_nothing_is_refused(school):
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])

    with pytest.raises(Invalid, match="куда переносится"):
        move_lesson(conn, school["child_id"], slot_id, MONDAY)


def test_a_move_that_only_changes_the_room_is_accepted(school):
    """Урок в другом кабинете — тоже перенос, а форма отвечала «укажите, куда»."""
    conn = school["conn"]
    slot_id = add_slot(
        conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"], room="214"
    )

    move_lesson(conn, school["child_id"], slot_id, MONDAY, new_room="301")

    [lesson] = day_schedule(conn, school["child_id"], MONDAY)
    assert (lesson.room, lesson.lesson_no, lesson.status) == ("301", 1, "moved")


def test_added_lesson_appears_without_any_slot(school):
    conn = school["conn"]
    add_lesson(
        conn,
        school["child_id"],
        TUESDAY,
        new_subject_id=school["russian"],
        new_lesson_no=7,
        new_time_from="15:00",
        note="консультация",
    )

    [lesson] = day_schedule(conn, school["child_id"], TUESDAY)
    assert lesson.status == "added"
    assert lesson.slot_id is None
    assert lesson.subject_name == "Русский язык"
    assert lesson.time_from == "15:00"


def test_override_for_unknown_slot_is_refused(school):
    with pytest.raises(NotFound):
        cancel_lesson(school["conn"], school["child_id"], 999, MONDAY)


def test_one_slot_cannot_be_cancelled_twice_in_a_day(school):
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])
    cancel_lesson(conn, school["child_id"], slot_id, MONDAY)

    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        cancel_lesson(conn, school["child_id"], slot_id, MONDAY)


def test_periods_of_one_child_cannot_overlap(school):
    with pytest.raises(Conflict, match="Сентябрь"):
        add_period(
            school["conn"], school["child_id"], "Осень", "2026-09-15", "2026-11-30"
        )


def test_overlapping_periods_of_different_children_are_fine(school, conn_factory):
    from app.profile.store import add_child

    conn = school["conn"]
    other = add_child(conn, "Кирилл", grade=1, login="uch52", password="пароль-ученика", now=NOW)

    assert add_period(conn, other, "Сентябрь", "2026-09-01", "2026-09-30")


def test_period_edit_does_not_collide_with_itself(school):
    update_period(
        school["conn"], school["period_id"], "Сентябрь и октябрь", "2026-09-01", "2026-10-31"
    )

    period = period_on(school["conn"], school["child_id"], date(2026, 10, 20))
    assert period["name"] == "Сентябрь и октябрь"


def test_period_cannot_end_before_it_starts(school):
    with pytest.raises(Invalid, match="раньше"):
        add_period(school["conn"], school["child_id"], "Задом наперёд", "2026-12-01", "2026-11-01")


def test_week_returns_all_seven_days(school):
    conn = school["conn"]
    add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])

    week = week_schedule(conn, school["child_id"], TUESDAY)

    assert [day.isoformat() for day, _ in week][0] == "2026-09-07"
    assert len(week) == 7
    assert [len(lessons) for _, lessons in week] == [1, 0, 0, 0, 0, 0, 0]


def test_overrides_are_listed_by_both_dates(school):
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])
    move_lesson(conn, school["child_id"], slot_id, MONDAY, new_date=date(2026, 9, 30))

    # Отрезок не содержит исходный день, но содержит день переноса.
    found = list_overrides(conn, school["child_id"], "2026-09-20", "2026-09-30")
    assert [row["action"] for row in found] == ["moved"]


def test_deleting_subject_removes_its_lessons(school):
    from app.deletion import delete_record

    conn = school["conn"]
    add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])
    delete_record(conn, "subject", school["math"], NOW)

    assert day_schedule(conn, school["child_id"], MONDAY) == []


def test_override_refuses_a_day_the_lesson_does_not_fall_on(school):
    """Отмена урока понедельника со вторником сохранялась «успешно» и молча.

    В расписании при этом не менялось ничего: замена ссылалась на день, в
    который этого урока нет.
    """
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])

    with pytest.raises(Invalid, match="вторник"):
        cancel_lesson(conn, school["child_id"], slot_id, TUESDAY)


def test_override_refuses_a_day_outside_the_period(school):
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])

    with pytest.raises(Invalid, match="вне срока"):
        cancel_lesson(conn, school["child_id"], slot_id, date(2026, 10, 5))


def test_override_refuses_a_slot_of_another_child(school, conn_factory):
    """Перепутанный в форме ребёнок давал замену, ссылающуюся на чужой урок."""
    from app.profile.store import add_child, add_subject

    conn = school["conn"]
    other = add_child(conn, "Маша", grade=2, login="uch52", password="пароль", now=NOW)
    other_period = add_period(conn, other, "Сентябрь", "2026-09-01", "2026-09-30", "2026-09-07")
    other_slot = add_slot(
        conn, other_period, weekday=1, lesson_no=1,
        subject_id=add_subject(conn, other, "Чтение", 2026),
    )

    with pytest.raises(NotFound):
        cancel_lesson(conn, school["child_id"], other_slot, MONDAY)


def test_added_lesson_refuses_a_subject_of_another_child(school):
    from app.profile.store import add_child, add_subject

    conn = school["conn"]
    other = add_child(conn, "Маша", grade=2, login="uch53", password="пароль", now=NOW)
    alien = add_subject(conn, other, "Чтение", 2026)

    with pytest.raises(Invalid, match="другому ученику"):
        add_lesson(
            conn, school["child_id"], MONDAY, new_subject_id=alien, new_lesson_no=7
        )


def test_a_lesson_moved_within_the_same_day_stays_marked(school):
    """Пометка «перенесён» пропадала: статус был `normal`, как у обычного урока."""
    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])
    move_lesson(conn, school["child_id"], slot_id, MONDAY, new_lesson_no=5)

    [lesson] = day_schedule(conn, school["child_id"], MONDAY)

    assert lesson.lesson_no == 5
    assert lesson.status == "moved"


def test_a_mark_lives_next_to_the_lesson_without_changing_it(school):
    """«В этот день контрольная» ничего не отменяет и никуда не переносит."""
    from app.schedule.store import add_mark, marks_index

    conn = school["conn"]
    slot_id = add_slot(conn, school["period_id"], weekday=1, lesson_no=1, subject_id=school["math"])
    add_mark(conn, school["child_id"], MONDAY, "test", slot_id=slot_id, moment=NOW)
    add_mark(conn, school["child_id"], MONDAY, "bring", text="альбом", moment=NOW)

    index = marks_index(conn, school["child_id"], MONDAY, MONDAY)
    [lesson] = day_schedule(conn, school["child_id"], MONDAY)

    assert lesson.status == "normal", "метка не меняет сам урок"
    assert [row["kind"] for row in index[(MONDAY.isoformat(), slot_id)]] == ["test"]
    assert index[(MONDAY.isoformat(), None)][0]["text"] == "альбом"


def test_a_lesson_cannot_be_moved_onto_an_occupied_one(school):
    """Проверялось, что исходный урок есть; занято ли место назначения — нет.

    Воспроизведено: перенос первого урока на второй при уже стоящем втором
    давал в дне два урока №2.
    """
    conn, child = school["conn"], school["child_id"]
    first = add_slot(conn, school["period_id"], 1, 1, school["math"])
    add_slot(conn, school["period_id"], 1, 2, school["russian"])

    with pytest.raises(Conflict, match="урок 2 уже занят"):
        move_lesson(conn, child, first, MONDAY, new_lesson_no=2)

    assert [lesson.lesson_no for lesson in day_schedule(conn, child, MONDAY)] == [1, 2]


def test_editing_a_slot_does_not_strand_its_cancellations(school):
    """Смена дня недели делает уже заведённую отмену невозможной.

    Замена оставалась в базе, ни на что не влияла и на экране не появлялась —
    а родитель был уверен, что урок отменён.
    """
    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])
    cancel_lesson(conn, child, slot, MONDAY, "учитель заболел")

    with pytest.raises(Conflict, match="2026-09-07"):
        update_slot(conn, slot, weekday=2, lesson_no=1, subject_id=school["math"])

    # Тот же день недели — правка проходит: исключение остаётся возможным.
    update_slot(conn, slot, weekday=1, lesson_no=3, subject_id=school["math"])


def test_a_lesson_inherits_the_teacher_of_its_subject(school):
    """Документ обещает «учитель слота перекрывает учителя предмета».

    Запросы соединялись только со `slot.teacher_id`: у обычного урока, где
    override не задан, преподаватель терялся вовсе.
    """
    from app.profile.store import update_subject

    conn, child = school["conn"], school["child_id"]
    update_subject(conn, school["math"], "Математика", 2026, school["teacher_id"])
    add_slot(conn, school["period_id"], 1, 1, school["math"])

    [lesson] = day_schedule(conn, child, MONDAY)
    assert lesson.teacher_name == "Пашкова Анна Ивановна"


def test_a_mark_follows_the_lesson_it_belongs_to(school):
    """Метка висит на паре «дата + урок» из сетки.

    При переносе на другой день урок появлялся там, а контрольная оставалась на
    исходной дате — пропадала с экрана ровно в тот день, когда её пишут.
    """
    from app.schedule.store import add_mark, marks_index

    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])
    add_mark(conn, child, MONDAY, "test", slot_id=slot, text="контрольная", moment=NOW)
    move_lesson(conn, child, slot, MONDAY, new_date=TUESDAY, new_lesson_no=1)

    [lesson] = [row for row in day_schedule(conn, child, TUESDAY) if row.status == "moved-in"]
    marks = marks_index(conn, child, MONDAY, TUESDAY)

    assert lesson.origin_date == MONDAY.isoformat()
    assert marks[(lesson.origin_date, lesson.slot_id)][0]["text"] == "контрольная"


def test_holidays_are_a_period_not_an_absence_of_one(school):
    """Каникулы нельзя было отличить от незаполненного расписания ничем."""
    conn, child = school["conn"], school["child_id"]
    holidays = add_period(conn, child, "Осенние", "2026-11-02", "2026-11-08", kind="holiday")

    assert period_on(conn, child, date(2026, 11, 3))["kind"] == "holiday"
    assert period_on(conn, child, date(2026, 10, 20)) is None
    with pytest.raises(Invalid, match="каникулы"):
        add_slot(conn, holidays, 1, 1, school["math"])


def test_a_grid_with_marked_lessons_cannot_be_turned_into_holidays(school):
    from app.schedule.store import add_mark

    conn, child, period = school["conn"], school["child_id"], school["period_id"]
    slot = add_slot(conn, period, 1, 1, school["math"])
    add_mark(conn, child, MONDAY, "test", slot_id=slot, moment=NOW)
    move_lesson(conn, child, slot, MONDAY, new_date=TUESDAY)

    with pytest.raises(Conflict, match="сетке"):
        update_period(conn, period, "Осенние", "2026-09-01", "2026-09-30", kind="holiday")

    assert period_on(conn, child, MONDAY)["kind"] == "study"
    [lesson] = day_schedule(conn, child, TUESDAY)
    assert lesson.slot_id == slot
    assert conn.execute("SELECT COUNT(*) FROM lesson_mark").fetchone()[0] == 1


def test_a_moved_start_preserves_duration_and_rejects_an_explicit_earlier_end(school):
    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"], time_from="08:30", time_to="09:15")
    with pytest.raises(Invalid, match="позже начала"):
        move_lesson(conn, child, slot, MONDAY, new_time_from="11:00", new_time_to="10:45")

    move_lesson(conn, child, slot, MONDAY, new_time_from="11:00")
    [lesson] = day_schedule(conn, child, MONDAY)
    assert (lesson.time_from, lesson.time_to) == ("11:00", "11:45")


def test_a_period_can_be_copied_into_the_next_one(school):
    """Новая четверть отличается парой уроков, а вбивать приходилось всю сетку."""
    from app.schedule.store import copy_period, list_slots

    conn, child = school["conn"], school["child_id"]
    add_slot(conn, school["period_id"], 1, 1, school["math"], room="211")
    add_slot(conn, school["period_id"], 2, 1, school["russian"])
    cancel_lesson(conn, child, 1, MONDAY)

    fresh = copy_period(conn, school["period_id"], "Октябрь", "2026-10-01", "2026-10-31")

    copied = list_slots(conn, fresh)
    assert [(row["weekday"], row["lesson_no"], row["room"]) for row in copied] == [
        (1, 1, "211"),
        (2, 1, None),
    ]
    # Разовые отмены привязаны к датам прошлой четверти и не копируются.
    assert list_overrides(conn, child, "2026-10-01", "2026-10-31") == []
    assert len(list_slots(conn, school["period_id"])) == 2, "старый период не тронут"


def test_copying_a_grid_with_a_subject_missing_this_year_is_refused(school):
    """Не нашлось предмета текущего года — слот молча ссылался на прошлогодний.

    Новая четверть начинала жить на записях прошлого года, которых нет ни в
    одном рабочем списке, и заметить это было нечем. Отказ называет предмет и
    ничего не заводит: половина сетки хуже, чем понятная причина.
    """
    from app.profile.store import add_subject
    from app.schedule.store import copy_period, list_periods

    conn, child = school["conn"], school["child_id"]
    last_year = add_subject(conn, child, "Природоведение", 2025)
    add_slot(conn, school["period_id"], 1, 1, school["math"])
    add_slot(conn, school["period_id"], 2, 1, last_year)

    with pytest.raises(Conflict, match="Природоведение"):
        copy_period(conn, school["period_id"], "Октябрь", "2026-10-01", "2026-10-31")

    assert len(list_periods(conn, child)) == 1, "период не заведён"


def test_a_failed_copy_leaves_no_empty_period(school):
    """Период и сетка писались двумя транзакциями.

    Упади вставка слотов — в базе оставалась пустая четверть, которая выглядит
    заведённой, а уроков в ней нет.
    """
    import sqlite3

    from app.schedule.store import copy_period, list_periods

    conn, child = school["conn"], school["child_id"]
    add_slot(conn, school["period_id"], 1, 1, school["math"])
    conn.execute(
        "CREATE TEMP TRIGGER refuse_slot BEFORE INSERT ON schedule_slot"
        " BEGIN SELECT RAISE(ABORT, 'слот не записан'); END"
    )

    with pytest.raises(sqlite3.IntegrityError):
        copy_period(conn, school["period_id"], "Октябрь", "2026-10-01", "2026-10-31")

    assert len(list_periods(conn, child)) == 1, "пустой период не остался"


# --- занятость места назначения (аудит 2026-09-16) --------------------------


def test_two_added_lessons_cannot_take_the_same_slot(school):
    """`moving=None` исключал из проверки ВСЕ разовые уроки — у них `slot_id` тоже None."""
    conn, child = school["conn"], school["child_id"]
    add_lesson(
        conn, child, MONDAY, new_subject_id=school["math"], new_lesson_no=1
    )

    with pytest.raises(Conflict):
        add_lesson(
            conn, child, MONDAY, new_subject_id=school["russian"], new_lesson_no=1
        )


def test_moving_a_weekly_lesson_onto_its_own_next_occurrence_is_refused(school):
    """Из проверки исключался слот целиком, а не переносимое занятие.

    Еженедельный урок, перенесённый с 7 на 14 сентября, попадал в день, где то
    же самое стоит по сетке: в 14-м оказывалось два урока №1.
    """
    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])

    with pytest.raises(Conflict):
        move_lesson(conn, child, slot, MONDAY, new_date=NEXT_MONDAY, new_lesson_no=1)


def test_moving_to_another_day_without_a_number_checks_the_lessons_own_number(school):
    """Без `new_lesson_no` проверка занятости не делалась вовсе.

    Перенесённый урок встаёт под номером своего слота, и тот же перенос с 7 на
    14 сентября, но без номера, ставил в 14-е второй урок №1.
    """
    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])

    with pytest.raises(Conflict, match="урок 1 уже занят"):
        move_lesson(conn, child, slot, MONDAY, new_date=NEXT_MONDAY)

    # На свободный день перенос без номера по-прежнему проходит.
    move_lesson(conn, child, slot, MONDAY, new_date=TUESDAY)
    assert [lesson.lesson_no for lesson in day_schedule(conn, child, TUESDAY)] == [1]


def test_moving_a_lesson_within_its_own_day_is_still_allowed(school):
    """Само переносимое занятие себе не мешает — иначе перенести нельзя ничего."""
    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])

    move_lesson(conn, child, slot, MONDAY, new_lesson_no=3)

    numbers = [lesson.lesson_no for lesson in day_schedule(conn, child, MONDAY)]
    assert numbers == [3]


def test_moving_a_lesson_cannot_overlap_another_occurrence_of_its_slot(school):
    conn, child = school["conn"], school["child_id"]
    slot = add_slot(conn, school["period_id"], 1, 1, school["math"])
    move_lesson(conn, child, slot, MONDAY, new_date=NEXT_MONDAY, new_lesson_no=2)

    with pytest.raises(Conflict, match="урок 2 уже занят"):
        move_lesson(conn, child, slot, NEXT_MONDAY, new_lesson_no=2)
