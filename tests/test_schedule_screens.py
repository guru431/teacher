from datetime import UTC, date, datetime

import pytest

# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)

MONDAY = datetime(2026, 9, 7, 8, 0, tzinfo=UTC)


@pytest.fixture
def frozen_monday(monkeypatch):
    """Экраны расписания читают «сегодня» — календарь на время теста замирает.

    Без этого «сегодня и завтра» проверялись бы только в тот день недели,
    когда прогнали тесты: в субботу набор краснел бы сам по себе.
    """
    monkeypatch.setattr("app.web.routes_child.now", lambda: MONDAY)
    monkeypatch.setattr("app.web.routes_parent.now", lambda: MONDAY)
    # «Сегодня» у семьи считается в её зоне, а не в UTC, и берётся отдельной
    # функцией — замереть должна и она.
    monkeypatch.setattr("app.web.routes_child.local_today", lambda: MONDAY.date())
    monkeypatch.setattr("app.web.routes_parent.local_today", lambda: MONDAY.date())
    return MONDAY.date()


@pytest.fixture
def week(client, conn_factory, accounts):
    """Период на сентябрь и два урока в понедельник у ребёнка #1."""
    from app.profile.store import add_subject
    from app.schedule.store import add_period, add_slot

    with conn_factory() as conn:
        math = add_subject(conn, 1, "Математика", 2026)
        russian = add_subject(conn, 1, "Русский язык", 2026)
        period = add_period(conn, 1, "Сентябрь", "2026-09-01", "2026-09-30", "2026-09-07")
        first = add_slot(
            conn, period, weekday=1, lesson_no=1, subject_id=math, time_from="08:30", room="214"
        )
        add_slot(conn, period, weekday=1, lesson_no=2, subject_id=russian)
        return {"period": period, "math": math, "russian": russian, "slot": first}


def test_child_sees_own_week(client, child_login, week, frozen_monday):
    child_login()

    page = client.get("/child/1/schedule")

    assert page.status_code == 200
    assert "Математика" in page.text
    assert "08:30" in page.text
    assert "каб. 214" in page.text
    assert "сегодня" in page.text


def test_child_cannot_open_someone_elses_week(client, child_login, conn_factory, week):
    from app.profile.store import add_child

    with conn_factory() as conn:
        other = add_child(conn, "Кирилл", grade=1, login="uch41", password="пароль-ученика", now=NOW)
    child_login()

    # 404, а не 403: 403 подтвердил бы, что такой ребёнок существует.
    assert client.get(f"/child/{other}/schedule").status_code == 404


def test_week_can_be_switched(client, parent_login, week, frozen_monday):
    parent_login()

    page = client.get("/child/1/schedule?week=2026-09-14")

    assert page.status_code == 200
    assert "14.09.2026" in page.text


def test_broken_week_parameter_is_a_readable_error(client, parent_login, week):
    parent_login()

    page = client.get("/child/1/schedule?week=позавчера")

    assert page.status_code == 400
    assert "2026-09-07" in page.text


def test_card_shows_today_and_tomorrow(client, child_login, week, frozen_monday):
    child_login()

    page = client.get("/child/1")

    assert "Сегодня и завтра" in page.text
    assert "Математика" in page.text


def test_parent_screen_lists_the_grid(client, parent_login, week, frozen_monday):
    parent_login()

    page = client.get("/parent/schedule")

    assert page.status_code == 200
    assert "Сентябрь" in page.text
    assert "Математика" in page.text
    assert "Действует сейчас" in page.text


def test_parent_can_find_past_overrides_and_child_sees_marks_only_at_destination(
    client, parent_login, child_login, week, conn_factory, frozen_monday,
):
    from app.schedule.store import add_mark, cancel_lesson, move_lesson

    with conn_factory() as conn:
        old = cancel_lesson(conn, 1, week["slot"], "2026-09-07")
        add_mark(conn, 1, "2026-09-14", "test", slot_id=week["slot"], text="Неповторимая метка", moment=NOW)
        move_lesson(conn, 1, week["slot"], "2026-09-14", new_date="2026-09-16")
    parent_login()
    # Тестовая дата в фикстуре — 7 сентября. Сдвигаем только экран родителя.
    from unittest.mock import patch
    with patch("app.web.routes_parent.local_today", return_value=date(2026, 9, 14)):
        schedule = client.get("/parent/schedule").text
    assert "Прошедшие изменения" in schedule
    assert f"/parent/delete/override/{old}" in schedule
    child_login()
    page = client.get("/child/1/schedule?week=2026-09-14").text
    assert page.count("Неповторимая метка") == 1
    assert page.count("Подготовиться") == 1


def test_parent_edits_an_existing_slot_from_the_grid(client, parent_login, week, frozen_monday):
    parent_login()
    edit = f"/parent/schedule?lesson={week['slot']}"
    assert f'href="{edit}#lesson-edit"' in client.get("/parent/schedule").text

    fields = client.get(edit).text.split('id="lesson-edit"', 1)[1].split("</form>", 1)[0]
    assert '/parent/schedule/slots/edit"' in fields
    assert 'name="room" maxlength="30" value="214"' in fields
    assert f'<option value="{week["math"]}" selected>Математика</option>' in fields
    changed = client.post(
        "/parent/schedule/slots/edit",
        data={
            "slot_id": week["slot"], "weekday": 1, "lesson_no": 1, "subject_id": week["math"],
            "teacher_id": "", "time_from": "08:30", "room": "216",
        },
        follow_redirects=False,
    )
    assert changed.status_code == 303
    assert "каб. 216" in client.get("/child/1/schedule").text


def test_parent_moves_and_removes_a_day_mark_with_a_plan(
    client, parent_login, conn_factory, week, frozen_monday
):
    from app.schedule.store import add_mark
    from app.textbooks.store import add_chapter, add_textbook
    from app.tutor import preparation as prep
    from tests.conftest import confirmation_form

    with conn_factory() as conn:
        mark = add_mark(conn, 1, frozen_monday, "test", text="Контрольный зачёт", moment=MONDAY)
        book = add_textbook(conn, week["math"], "Математика")
        chapter = add_chapter(conn, book, "Дроби")
        plan = prep.save_preparation(conn, 1, mark, week["math"], [chapter], MONDAY)
        prep.review_chapter(conn, 1, mark, chapter, MONDAY)
    parent_login()

    edit = f"/parent/schedule?mark={mark}"
    assert f'href="{edit}#mark-edit"' in client.get("/parent/schedule").text
    fields = client.get(edit).text.split('id="mark-edit"', 1)[1].split("</form>", 1)[0]
    assert "Контрольный зачёт" in fields and 'value="2026-09-07"' in fields
    moved = client.post(
        "/parent/schedule/mark/edit",
        data={"mark_id": mark, "day": "2026-09-09", "kind": "test", "slot_id": "", "text": "Контрольный зачёт"},
        follow_redirects=False,
    )
    assert moved.status_code == 303
    with conn_factory() as conn:
        assert prep.test_mark(conn, 1, mark)["effective_date"] == "2026-09-09"
        same_plan, [reviewed] = prep.preparation(conn, 1, mark)
        assert same_plan["id"] == plan and reviewed["reviewed_at"] == MONDAY.isoformat()

    retyped = client.post(
        "/parent/schedule/mark/edit",
        data={"mark_id": mark, "day": "2026-09-09", "kind": "note"},
        follow_redirects=False,
    )
    assert retyped.status_code == 409

    remove = f"/parent/delete/mark/{mark}"
    preview = client.get(remove)
    assert "планов подготовки: 1" in preview.text and "отметок повторения: 1" in preview.text
    assert client.post(remove, data=confirmation_form(preview), follow_redirects=False).status_code == 303
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM lesson_mark").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM preparation").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM schedule_slot").fetchone()[0] == 2


def test_parent_adds_period_and_slot_through_forms(client, parent_login, conn_factory, accounts):
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Биология", 2026)
    parent_login()

    created = client.post(
        "/parent/schedule/periods",
        data={
            "child_id": 1,
            "name": "Второе полугодие",
            "date_from": "2027-01-10",
            "date_to": "2027-05-30",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303

    with conn_factory() as conn:
        row = conn.execute("SELECT id, parity_anchor_date FROM schedule_period").fetchone()
        period = row["id"]
        assert row["parity_anchor_date"] == "2027-01-10"

    added = client.post(
        "/parent/schedule/slots",
        data={
            "period_id": period,
            "weekday": 3,
            "lesson_no": 4,
            "subject_id": subject,
            "time_from": "11:35",
            "week_parity": "every",
        },
        follow_redirects=False,
    )

    assert added.status_code == 303
    with conn_factory() as conn:
        slot = conn.execute("SELECT * FROM schedule_slot").fetchone()
    assert slot["weekday"] == 3
    assert slot["time_from"] == "11:35"


def test_cancelled_lesson_disappears_from_the_card(client, parent_login, conn_factory, week, frozen_monday):
    parent_login()

    client.post(
        "/parent/schedule/cancel",
        data={"child_id": 1, "slot_id": week["slot"], "day": "2026-09-07", "note": "карантин"},
        follow_redirects=False,
    )

    # Именно карточка сегодняшнего дня: ниже по странице «Математика» остаётся
    # и как предмет школьной полки, и как урок ближайшего учебного дня —
    # поиск по всей странице ничего не доказывает.
    page = client.get("/child/1").text
    today_block = page.split('class="day-card day-today"')[1].split("</article>")[0]
    assert "Математика" not in today_block, "карточка отвечает «что брать с собой»"
    assert "Русский язык" in today_block, "остальные уроки дня на месте"

    week_page = client.get("/child/1/schedule")
    assert "отменён" in week_page.text, "в расписании отмена видна"
    assert "карантин" in week_page.text


def test_schedule_conflict_is_409_not_500(client, parent_login, week):
    parent_login()

    clash = client.post(
        "/parent/schedule/periods",
        data={
            "child_id": 1,
            "name": "Ещё сентябрь",
            "date_from": "2026-09-15",
            "date_to": "2026-10-15",
        },
    )

    assert clash.status_code == 409
    assert "пересекается" in clash.text


def test_bad_date_is_400_not_500(client, parent_login, accounts):
    parent_login()

    broken = client.post(
        "/parent/schedule/periods",
        data={"child_id": 1, "name": "Кривой", "date_from": "2026-13-45", "date_to": "2026-12-01"},
    )

    assert broken.status_code == 400


def test_deleting_period_lists_what_goes_with_it(client, parent_login, week):
    parent_login()

    confirm = client.get(f"/parent/delete/period/{week['period']}")

    assert confirm.status_code == 200
    assert "уроков в сетке: 2" in confirm.text


def test_slot_deletion_removes_it_from_the_week(client, parent_login, conn_factory, week, frozen_monday):
    from tests.conftest import confirmation_form

    parent_login()

    path = f"/parent/delete/slot/{week['slot']}"
    client.post(path, data=confirmation_form(client.get(path)), follow_redirects=False)

    page = client.get("/child/1/schedule")
    assert "Математика" not in page.text
    assert "Русский язык" in page.text


def test_schedule_screens_are_closed_to_anonymous(client, week):
    for path in ("/parent/schedule", "/child/1/schedule"):
        assert client.get(path, follow_redirects=False).status_code in (303, 403)


def test_child_cannot_reach_parent_schedule(client, child_login, week):
    child_login()

    assert client.get("/parent/schedule").status_code == 403


def test_the_card_answers_about_the_next_school_day_not_about_saturday(
    client, child_login, week, monkeypatch
):
    """В пятницу вечером ребёнок собирает рюкзак на понедельник.

    Карточка отвечала про календарное завтра — субботу, «уроков нет», — хотя
    вопрос был про ближайший учебный день.
    """
    friday = date(2026, 9, 11)
    monkeypatch.setattr("app.web.routes_child.local_today", lambda: friday)
    child_login()

    page = client.get("/child/1").text
    ahead = page.split('class="day-card"')[1].split("</article>")[0]

    assert "Дальше" in ahead and "понедельник" in ahead
    assert "Математика" in ahead


def test_a_day_without_a_period_is_not_called_a_holiday(
    client, child_login, conn_factory, week, monkeypatch
):
    """Отсутствие периода доказывает только отсутствие данных.

    Прежде оно прямо называлось каникулами: при первичной настройке и при
    забытом новом полугодии ребёнок читал «Каникулы» в обычный учебный день, а
    документ утверждал, что эти две ситуации сервис различает.
    """
    monkeypatch.setattr("app.web.routes_child.local_today", lambda: date(2026, 11, 3))
    child_login()

    page = client.get("/child/1").text
    today_card = page.split('class="day-card day-today"')[1].split("</article>")[0]
    assert "Расписание на этот день не задано" in today_card
    assert "аникул" not in today_card

    # Каникулы — это заявленный период, и только тогда они так и называются.
    from app.schedule.store import add_period

    with conn_factory() as conn:
        add_period(conn, 1, "Осенние", "2026-11-02", "2026-11-08", kind="holiday")

    page = client.get("/child/1").text
    assert "Осенние — каникулы" in page


def test_a_mark_is_visible_in_the_week(client, parent_login, child_login, week, frozen_monday):
    """«В этот день контрольная» — метка рядом с уроком, а не отмена с заметкой."""
    parent_login()
    client.post(
        "/parent/schedule/mark",
        data={"child_id": 1, "slot_id": week["slot"], "day": "2026-09-07", "kind": "test"},
        follow_redirects=False,
    )
    client.post(
        "/parent/schedule/mark",
        data={"child_id": 1, "day": "2026-09-07", "kind": "bring", "text": "альбом"},
        follow_redirects=False,
    )

    child_login()
    page = client.get("/child/1/schedule").text

    assert "контрольная" in page
    assert "принести: альбом" in page


def test_a_day_mark_is_shown_once_with_one_off_lessons(client, child_login, week, frozen_monday, conn_factory):
    from app.schedule.store import add_lesson, add_mark

    with conn_factory() as conn:
        add_mark(conn, 1, frozen_monday, "bring", text="Папка", moment=MONDAY)
        add_lesson(conn, 1, frozen_monday, new_subject_id=week["math"], new_lesson_no=3)
        add_lesson(conn, 1, frozen_monday, new_subject_id=week["russian"], new_lesson_no=4)
    child_login()

    assert client.get("/child/1/schedule").text.count("Папка") == 1
    assert client.get("/child/1").text.count("Папка") == 1


def test_a_week_distinguishes_empty_study_days_holidays_and_missing_periods(
    client, child_login, week, conn_factory
):
    from app.schedule.store import add_lesson, add_period

    with conn_factory() as conn:
        add_period(conn, 1, "Осенние", "2026-10-01", "2026-10-02", kind="holiday")
        add_lesson(conn, 1, "2026-10-02", new_subject_id=week["math"], new_lesson_no=1)
    child_login()

    page = client.get("/child/1/schedule?week=2026-09-28").text

    assert page.count("Расписание на этот день не задано") == 2
    assert page.count("Уроков нет") == 2
    assert page.count("Осенние — каникулы") == 2
    assert "Математика" in page
