"""Домашние задания, тесты по текущей теме и мотивация."""

from datetime import UTC, date, datetime

import pytest

from app.errors import Invalid, NotFound
from app.llm import LLMUnavailable, Reply
from app.tutor.homework import (
    add_homework,
    answer_quiz_item,
    list_homework,
    make_quiz,
    quiz_items,
    quiz_score,
    set_homework_status,
)
from app.tutor.motivation import standing, streak_of
from app.tutor.store import add_task

NOW = datetime(2026, 9, 6, 18, 0, tzinfo=UTC)
TODAY = date(2026, 9, 6)


@pytest.fixture
def school(client, conn_factory, accounts):
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        yield {"conn": conn, "subject": subject}


def test_homework_is_listed_by_due_date(school):
    conn, subject = school["conn"], school["subject"]
    add_homework(conn, 1, subject, "2026-09-10", "Упражнение 45", NOW)
    add_homework(conn, 1, subject, "2026-09-08", "Параграф 12", NOW)

    assert [row["text"] for row in list_homework(conn, 1)] == ["Параграф 12", "Упражнение 45"]


def test_done_homework_can_be_hidden_but_is_not_deleted(school):
    conn, subject = school["conn"], school["subject"]
    homework_id = add_homework(conn, 1, subject, "2026-09-10", "Упражнение 45", NOW)

    set_homework_status(conn, homework_id, 1, "done")

    assert list_homework(conn, 1, only_open=True) == []
    assert len(list_homework(conn, 1)) == 1


def test_homework_of_another_child_is_not_touched(school):
    conn, subject = school["conn"], school["subject"]
    homework_id = add_homework(conn, 1, subject, "2026-09-10", "Упражнение 45", NOW)

    with pytest.raises(NotFound):
        set_homework_status(conn, homework_id, 999, "done")


def test_homework_opens_a_real_session(client, child_login, school, monkeypatch):
    """Из задания открывается разбор — иначе это просто список дел."""
    monkeypatch.setattr(
        "app.tutor.store.ask", lambda *a, **k: Reply("Что известно?", "m", 1, 1, 0.0)
    )
    homework_id = add_homework(school["conn"], 1, school["subject"], "2026-09-10", "Упр. 45", NOW)
    child_login()

    opened = client.post(
        f"/homework/{homework_id}/discuss", data={"child_id": 1}, follow_redirects=False
    )

    assert opened.status_code == 303
    assert "/session/" in opened.headers["location"]
    with school["conn"] as conn:
        linked = conn.execute(
            "SELECT task_id FROM homework WHERE id = ?", (homework_id,)
        ).fetchone()["task_id"]
    assert linked is not None, "разбор должен остаться связан с домашкой"


def test_quiz_is_built_from_the_current_chapter(school, monkeypatch):
    """Вопросы по теме, которую проходят сейчас, а не по всей программе."""
    from app.textbooks.store import add_chapter, add_textbook, set_current_chapter

    conn, subject = school["conn"], school["subject"]
    book = add_textbook(conn, subject, "Математика 5")
    chapter = add_chapter(conn, book, "Деление с остатком", number="14")
    set_current_chapter(conn, book, chapter)

    seen = {}

    def fake_ask(conn_, role, messages, **kwargs):
        seen["prompt"] = messages[-1]["content"]
        return Reply('[{"statement": "17 : 5 — остаток?", "answer": "2"}]', "m", 1, 1, 0.0)

    monkeypatch.setattr("app.tutor.homework.ask", fake_ask)
    quiz_id = make_quiz(conn, 1, subject, NOW)

    assert "Деление с остатком" in seen["prompt"]
    assert [item["statement"] for item in quiz_items(conn, quiz_id)] == ["17 : 5 — остаток?"]


def test_quiz_answers_are_scored(school, monkeypatch):
    monkeypatch.setattr(
        "app.tutor.homework.ask",
        lambda *a, **k: Reply(
            '[{"statement": "2+2", "answer": "4"}, {"statement": "3+3", "answer": "6"}]',
            "m", 1, 1, 0.0,
        ),
    )
    conn = school["conn"]
    quiz_id = make_quiz(conn, 1, school["subject"], NOW)
    first, second = quiz_items(conn, quiz_id)

    assert answer_quiz_item(conn, first["id"], 1, "4", TODAY) is True
    assert answer_quiz_item(conn, second["id"], 1, "7", TODAY) is False
    assert quiz_score(conn, quiz_id) == (1, 2)


def test_quiz_without_a_model_is_a_readable_error(school, monkeypatch):
    def broken(*args, **kwargs):
        raise LLMUnavailable("нет связи")

    monkeypatch.setattr("app.tutor.homework.ask", broken)

    with pytest.raises(Invalid, match="не отвечает"):
        make_quiz(school["conn"], 1, school["subject"], NOW)


def _worked_on(conn, child_id, days):
    """Учебное действие ребёнка в каждый из этих дней — реплика в разборе."""
    task = add_task(conn, child_id, "Задача", NOW)
    session = conn.execute(
        "INSERT INTO session (child_id, task_id, started_at) VALUES (?, ?, ?)",
        (child_id, task, f"{days[0]}T09:00:00"),
    ).lastrowid
    for day in days:
        conn.execute(
            "INSERT INTO message (session_id, role, content, created_at)"
            " VALUES (?, 'child', 'Мой ответ: 15', ?)",
            (session, f"{day}T10:00:00"),
        )
    conn.commit()
    return task


def test_streak_survives_a_day_that_has_not_started_yet(school):
    """Сегодняшнее утро без занятий не обнуляет вчерашнюю серию."""
    conn = school["conn"]
    _worked_on(conn, 1, ("2026-09-04", "2026-09-05"))

    assert streak_of(conn, 1, TODAY) == 2, "серия считается от вчера, если сегодня ещё не занимались"


def test_streak_breaks_on_a_skipped_day(school):
    conn = school["conn"]
    _worked_on(conn, 1, ("2026-09-01", "2026-09-05"))

    assert streak_of(conn, 1, TODAY) == 1


def test_streak_counts_learning_not_opened_screens(school):
    """День активности — это учебное действие, а не открытый пустой разбор.

    Счёт по датам НАЧАЛА разборов врал в обе стороны: открыл экран и закрыл —
    день засчитан; провёл вечер за тестами — не засчитан ни одного.
    """
    conn = school["conn"]
    task = add_task(conn, 1, "Задача", NOW)
    conn.execute(
        "INSERT INTO session (child_id, task_id, started_at)"
        " VALUES (1, ?, '2026-09-05T10:00:00')",
        (task,),
    )
    conn.commit()
    assert streak_of(conn, 1, TODAY) == 0, "пустой открытый разбор — не занятие"

    quiz = conn.execute(
        "INSERT INTO quiz (child_id, subject_id, created_at) VALUES (1, ?, ?)",
        (school["subject"], NOW.isoformat()),
    ).lastrowid
    conn.execute(
        "INSERT INTO quiz_item (quiz_id, statement, answer, given, correct, answered_at)"
        " VALUES (?, '2+2', '4', '4', 1, '2026-09-05')",
        (quiz,),
    )
    conn.commit()
    assert streak_of(conn, 1, TODAY) == 1, "вечер за тестами — учебный день"


def test_family_goal_counts_everyone_not_one_child(school, conn_factory):
    """Цель общая: рейтинга между детьми разного возраста быть не должно."""
    from app.profile.store import add_child

    conn = school["conn"]
    other = add_child(conn, "Младший", grade=1, login="mladshiy", password="пароль", now=NOW)
    for child in (1, other):
        task = add_task(conn, child, "Задача", NOW)
        conn.execute(
            "INSERT INTO session (child_id, task_id, started_at, ended_at, outcome,"
            " outcome_source) VALUES (?, ?, '2026-09-06T10:00:00', '2026-09-06T10:30:00',"
            " 'solved', 'checked')",
            (child, task),
        )
    conn.commit()

    assert standing(conn, 1, TODAY).family_done == 2


def test_self_reported_solving_is_counted_apart_from_checked(school):
    """«Я решил сам» — полезное действие, но не измеренный результат.

    Прежде самоотчёт и проверенный ответ писались одним `outcome = 'solved'`,
    и родитель видел их одной цифрой «решено самим».
    """
    conn = school["conn"]
    for source in ("checked", "self_report"):
        task = add_task(conn, 1, "Задача", NOW)
        conn.execute(
            "INSERT INTO session (child_id, task_id, started_at, ended_at, outcome,"
            " outcome_source) VALUES (1, ?, '2026-09-06T10:00:00', '2026-09-06T10:30:00',"
            " 'solved', ?)",
            (task, source),
        )
    conn.commit()

    result = standing(conn, 1, TODAY)
    assert (result.solved, result.self_reported) == (1, 1)


def test_homework_screen_shows_tasks_and_streak(client, child_login, school):
    add_homework(school["conn"], 1, school["subject"], "2026-09-10", "Упражнение 45", NOW)
    child_login()

    page = client.get("/child/1/homework")

    assert page.status_code == 200
    assert "Упражнение 45" in page.text
    assert "дней подряд" in page.text


def test_child_cannot_see_another_childs_homework(client, child_login, conn_factory, school):
    from app.profile.store import add_child

    with conn_factory() as conn:
        other = add_child(conn, "Другой", grade=2, login="drugoy", password="пароль", now=NOW)
    child_login()

    assert client.get(f"/child/{other}/homework").status_code == 404
