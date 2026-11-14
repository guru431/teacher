from datetime import UTC, date, datetime

import pytest

from app.deletion import delete_record, describe_deletion
from app.profile.store import add_subject
from app.schedule.store import add_mark, add_period, add_slot, cancel_lesson
from app.textbooks.store import add_chapter, add_textbook, get_current_chapter, set_current_chapter
from app.tutor.homework import add_homework, current_chapters
from app.tutor.store import add_task, ensure_topic, finish, record_mastery, start_session

NOW = datetime(2026, 9, 6, 12, tzinfo=UTC)


@pytest.mark.parametrize("practice_answer", ["15", ""])
def test_parent_has_no_answer_fields_in_quiz_or_practice(
    client, conn_factory, parent_login, child_login, practice_answer
):
    parent_login()
    with conn_factory() as conn:
        task = add_task(conn, 1, "Задача", NOW, answer="15")
        session = start_session(conn, 1, task, NOW)
        practice = conn.execute("INSERT INTO practice_item (task_id, statement, answer, difficulty, created_at) VALUES (?, 'Практика', ?, 1, ?)", (task, practice_answer, NOW.isoformat())).lastrowid
        quiz = conn.execute("INSERT INTO quiz (child_id, created_at) VALUES (1, ?)", (NOW.isoformat(),)).lastrowid
        item = conn.execute("INSERT INTO quiz_item (quiz_id, statement, answer) VALUES (?, 'Вопрос', '15')", (quiz,)).lastrowid
        conn.execute(
            "UPDATE quiz_item SET given = '0', correct = 0, answered_at = ? WHERE id = ?",
            (NOW.isoformat(), item),
        )
        conn.commit()
    page = client.get(f"/session/{session}").text
    assert 'name="given"' not in page
    assert f'action="/practice/{practice}/discuss"' not in page
    assert client.post(f"/practice/{practice}/discuss", data={"session_id": session}, follow_redirects=False).status_code == 400
    quiz_page = client.get(f"/quiz/{quiz}").text
    assert 'name="given"' not in quiz_page
    assert f'action="/quiz/item/{item}/discuss"' not in quiz_page
    assert client.post(f"/quiz/item/{item}", data={"given": "15", "quiz_id": quiz}, follow_redirects=False).status_code == 400
    assert client.post(f"/quiz/item/{item}/discuss", data={"quiz_id": quiz}, follow_redirects=False).status_code == 400
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM session").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM message").fetchone()[0] == 0
    child_login()
    assert f'action="/quiz/item/{item}/discuss"' in client.get(f"/quiz/{quiz}").text
    if not practice_answer:
        assert f'action="/practice/{practice}/discuss"' in client.get(f"/session/{session}").text


def test_family_home_shows_a_real_request_for_help(client, conn_factory, parent_login):
    parent_login()
    with conn_factory() as conn:
        task = add_task(conn, 1, "Не понимаю дроби", NOW)
        session = start_session(conn, 1, task, NOW)
        finish(conn, session, 1, "gave_up", NOW)
    page = client.get("/")
    assert "Ждут взрослого" in page.text and "Не понимаю дроби" in page.text
    assert f'href="/session/{session}"' in page.text


def test_first_mistake_and_lost_streak_are_observations(client, conn_factory, parent_login):
    parent_login()
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        topic = ensure_topic(conn, subject, None)
        record_mastery(conn, 1, topic, correct=False, today=date(2026, 9, 6))
        conn.commit()
    assert "пока нужна помощь" in client.get("/parent/progress/1").text


def test_deletion_describes_homework_and_schedule_cascades(client, conn_factory, accounts):
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        homework = add_homework(conn, 1, subject, "2026-09-08", "Задание", NOW)
        period = add_period(conn, 1, "Сентябрь", "2026-09-01", "2026-09-30")
        slot = add_slot(conn, period, 1, 1, subject)
        add_mark(conn, 1, "2026-09-07", "test", slot_id=slot, moment=NOW)
        cancel_lesson(conn, 1, slot, "2026-09-07")
        assert "домашних заданий: 1" in describe_deletion(conn, "subject", subject)[2]
        for kind, record_id in [("slot", slot), ("period", period)]:
            losses = describe_deletion(conn, kind, record_id)[2]
            assert "меток уроков: 1" in losses and "отмен и переносов: 1" in losses
        delete_record(conn, "subject", subject, NOW)
        assert conn.execute("SELECT 1 FROM homework WHERE id = ?", (homework,)).fetchone() is None


def test_theme_follows_account_across_shared_device_logins(client, parent_login, child_login):
    parent_login()
    assert client.post("/parent/appearance", data={"theme": "dark", "density": "compact"}).status_code == 200
    client.post("/parent/children/view", data={"child_id": 1, "theme": "system", "density": "comfortable"})
    assert 'class="theme-dark density-compact' in client.get("/").text
    client.post("/logout")
    assert 'class="theme-light density-comfortable' in client.get("/login").text
    child_login()
    assert 'class="theme-system density-comfortable' in client.get("/child/1").text


def test_new_edition_preserves_history_but_requires_outline_review(client, conn_factory, parent_login):
    from app.textbooks.store import outline_identity_of, update_textbook
    parent_login()
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        book = add_textbook(conn, subject, "Учебник", "Автор", "1", 2025)
        chapter = add_chapter(conn, book, "Старый параграф", "1")
        set_current_chapter(conn, book, chapter)
        update_textbook(conn, book, "Учебник", "Автор", "1", 2025)
        assert get_current_chapter(conn, book)["id"] == chapter
        update_textbook(conn, book, "Учебник", "Автор", "2", 2026)
        assert get_current_chapter(conn, book) is None
        assert current_chapters(conn, subject) == []
        assert conn.execute("SELECT is_current FROM chapter WHERE id = ?", (chapter,)).fetchone()[0] == 1
        page = client.get("/parent/child/1")
        assert "Сверьте все сохранённые главы" in page.text
        assert client.post(f"/parent/textbooks/{book}/confirm-outline", data={"stamp": "прежнее издание"}, follow_redirects=False).status_code == 409
        row = conn.execute("SELECT * FROM textbook WHERE id = ?", (book,)).fetchone()
        client.post(f"/parent/textbooks/{book}/confirm-outline", data={"stamp": outline_identity_of(row)})
        assert get_current_chapter(conn, book)["id"] == chapter


def test_empty_chosen_year_is_explained_without_hiding_old_homework(client, conn_factory, parent_login):
    parent_login()
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        add_homework(conn, 1, subject, "2027-09-10", "Старая домашка", NOW)
        conn.execute("UPDATE child SET active_year = 2027 WHERE id = 1")
        conn.commit()
    assert "Выбран 2027/28 год" in client.get("/parent/child/1").text
    assert "Старая домашка" in client.get("/child/1/homework").text
