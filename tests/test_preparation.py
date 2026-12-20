from datetime import UTC, date, datetime

import pytest

from app.errors import Invalid, NotFound
from app.llm import Reply
from app.profile.store import add_subject
from app.schedule.store import add_mark, add_period, add_slot, cancel_lesson, move_lesson, update_slot
from app.textbooks.store import add_chapter, add_textbook
from app.tutor import preparation as prep

NOW = datetime(2026, 9, 6, 12, tzinfo=UTC)


@pytest.fixture
def preparation_school(client, conn_factory, accounts):
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        book = add_textbook(conn, subject, "Математика", "Автор", "1", 2026)
        chapters = [add_chapter(conn, book, title, str(i)) for i, title in enumerate(["Дроби", "Уравнения"], 1)]
        period = add_period(conn, 1, "Сентябрь", "2026-09-01", "2026-09-30")
        slot = add_slot(conn, period, 1, 1, subject)
        mark = add_mark(conn, 1, "2026-09-07", "test", slot_id=slot, text="Дроби и уравнения", moment=NOW)
        yield conn, subject, book, chapters, slot, mark


def test_preparation_tracks_move_and_stops_reminding_when_cancelled(preparation_school):
    from app.deletion import delete_record
    conn, subject, book, chapters, slot, mark = preparation_school
    prep.save_preparation(conn, 1, mark, subject, chapters, NOW)
    change = move_lesson(conn, 1, slot, "2026-09-07", new_date="2026-09-09")
    assert prep.test_mark(conn, 1, mark)["effective_date"] == "2026-09-09"
    assert prep.upcoming_tests(conn, 1, date(2026, 9, 8))[0]["id"] == mark
    delete_record(conn, "override", change, NOW)
    cancel_lesson(conn, 1, slot, "2026-09-07")
    assert prep.upcoming_tests(conn, 1, date(2026, 9, 6)) == []
    with pytest.raises(Invalid, match="отменён"):
        prep.review_chapter(conn, 1, mark, chapters[0], NOW)
    assert len(prep.preparation(conn, 1, mark)[1]) == 2


def test_review_progress_keeps_chapters_and_mastery_separate(preparation_school):
    conn, subject, book, chapters, slot, mark = preparation_school
    prep.save_preparation(conn, 1, mark, subject, chapters, NOW)
    prep.review_chapter(conn, 1, mark, chapters[0], NOW)
    _, rows = prep.preparation(conn, 1, mark)
    assert [bool(row["reviewed_at"]) for row in rows] == [True, False]
    assert conn.execute("SELECT COUNT(*) FROM mastery").fetchone()[0] == 0
    prep.save_preparation(conn, 1, mark, subject, chapters[:1], NOW)
    assert prep.preparation(conn, 1, mark)[1][0]["reviewed_at"]


def test_upcoming_tests_reads_all_marks_in_one_query(preparation_school):
    conn, subject, _, _, slot, mark = preparation_school
    move_lesson(conn, 1, slot, "2026-09-07", new_date="2026-09-09")
    end = add_mark(conn, 1, "2026-09-22", "test", moment=NOW)
    add_mark(conn, 1, "2026-09-23", "test", moment=NOW)
    queries = []
    conn.set_trace_callback(queries.append)
    try:
        upcoming = prep.upcoming_tests(conn, 1, date(2026, 9, 8))
    finally:
        conn.set_trace_callback(None)

    assert [(row["id"], row["subject_id"], row["days_left"]) for row in upcoming] == [
        (mark, subject, 1), (end, None, 14),
    ]
    assert len(queries) == 1


def test_preparation_ownership_and_subject_validation(preparation_school):
    conn, subject, book, chapters, slot, mark = preparation_school
    other = add_subject(conn, 1, "Русский", 2026)
    with pytest.raises(NotFound):
        prep.save_preparation(conn, 999, mark, subject, chapters, NOW)
    with pytest.raises(Invalid, match="предмет"):
        prep.save_preparation(conn, 1, mark, other, chapters, NOW)
    with pytest.raises(Invalid, match="глав"):
        prep.save_preparation(conn, 1, mark, subject, [], NOW)
    assert prep.preparation(conn, 1, mark) == (None, [])


def test_day_mark_requires_subject_and_opens_real_chapter_quiz(preparation_school, client, child_login, monkeypatch):
    conn, subject, book, chapters, slot, mark = preparation_school
    day_mark = add_mark(conn, 1, "2026-09-09", "test", moment=NOW)
    monkeypatch.setattr("app.web.routes_tutor.local_today", lambda: date(2026, 9, 6))
    child_login()
    path = f"/child/1/prepare/{day_mark}"
    assert client.get(path).status_code == 200
    assert client.post(path, data={"chapter_ids": chapters}, follow_redirects=False).status_code == 422
    assert client.post(path, data={"subject_id": subject, "chapter_ids": chapters}).status_code == 200
    calls = []
    def quiz(conn, role, messages, **kwargs):
        calls.append(messages)
        return Reply('[{"statement":"Сколько будет дважды два?","answer":"4"}]', "m", 1, 1, 0)
    monkeypatch.setattr("app.tutor.homework.ask", quiz)
    response = client.post("/child/1/quiz", data={"subject_id": subject, "chapter_id": chapters[0]})
    assert response.status_code == 200
    assert conn.execute("SELECT chapter_id FROM quiz").fetchone()[0] == chapters[0]
    assert "Дроби" in str(calls) and "Уравнения" not in str(calls)


def test_parent_sees_preparation_but_cannot_answer_for_child(preparation_school, client, parent_login):
    conn, subject, book, chapters, slot, mark = preparation_school
    prep.save_preparation(conn, 1, mark, subject, chapters, NOW)
    parent_login()
    assert client.get(f"/child/1/prepare/{mark}").status_code == 200
    assert client.post(f"/child/1/prepare/{mark}/review/{chapters[0]}", follow_redirects=False).status_code == 400


def test_preparation_resumes_the_existing_quiz_then_counts_it_as_done(
    preparation_school, client, child_login, monkeypatch,
):
    conn, subject, _, chapters, _, mark = preparation_school
    prep.save_preparation(conn, 1, mark, subject, chapters, NOW)
    child_login()
    monkeypatch.setattr("app.web.routes_tutor.now", lambda: NOW)
    calls = []

    def quiz(conn, role, messages, **kwargs):
        calls.append(role)
        return Reply('[{"statement":"Дважды два?","answer":"4"},{"statement":"Трижды три?","answer":"9"}]', "m", 1, 1, 0)

    monkeypatch.setattr("app.tutor.homework.ask", quiz)
    generated = client.post("/child/1/quiz", data={
        "subject_id": subject, "chapter_id": chapters[0], "preparation_mark_id": mark,
    }, follow_redirects=False)
    quiz_id = int(generated.headers["location"].rsplit("/", 1)[-1])
    first, second = conn.execute("SELECT id FROM quiz_item WHERE quiz_id = ? ORDER BY id", (quiz_id,)).fetchall()
    client.post(f"/quiz/item/{first[0]}", data={"quiz_id": quiz_id, "given": "4"})
    path = f"/child/1/prepare/{mark}"
    page = client.get(path).text
    assert f'href="/quiz/{quiz_id}">Продолжить · 1 из 2</a>' in page
    assert client.get(generated.headers["location"]).status_code == 200 and calls == ["quiz"]
    client.post(f"/quiz/item/{second[0]}", data={"quiz_id": quiz_id, "given": "9"})
    page = client.get(path).text
    assert "Продолжить ·" not in page and "завершено тестов: 1" in page


def test_changing_lesson_subject_pauses_its_plan(preparation_school, client, child_login):
    conn, subject, _, chapters, slot, mark = preparation_school
    prep.save_preparation(conn, 1, mark, subject, chapters, NOW)
    prep.review_chapter(conn, 1, mark, chapters[0], NOW)
    new_subject = add_subject(conn, 1, "Биология", 2026)
    update_slot(conn, slot, 1, 1, new_subject)
    child_login()
    path = f"/child/1/prepare/{mark}"
    assert "У контрольной новый предмет" in client.get(path).text
    assert client.post(f"{path}/review/{chapters[0]}").status_code == 400
    assert client.post("/child/1/quiz", data={
        "subject_id": subject, "chapter_id": chapters[0], "preparation_mark_id": mark,
    }).status_code == 400
    assert prep.preparation(conn, 1, mark)[1][0]["reviewed_at"] == NOW.isoformat()
