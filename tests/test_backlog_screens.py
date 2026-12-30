from datetime import UTC, date, datetime

import pytest

from app.deletion import delete_record, describe_deletion
from app.profile.store import add_subject
from app.schedule.store import add_mark, add_period, add_slot, cancel_lesson
from app.textbooks.store import add_chapter, add_textbook, get_current_chapter, set_current_chapter
from app.tutor.homework import add_homework, current_chapters
from app.tutor.store import add_task, ensure_topic, finish, record_mastery, start_session

NOW = datetime(2026, 9, 6, 12, tzinfo=UTC)


def test_parent_cannot_start_a_child_study_action(client, conn_factory, parent_login):
    parent_login()
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        homework = add_homework(conn, 1, subject, "2026-09-08", "Задание", NOW)
        topic = ensure_topic(conn, subject, None)
    for path, data in [
        ("/child/1/ask", {"text": "Решить пример"}),
        (f"/homework/{homework}/discuss", {"child_id": 1}),
        ("/child/1/quiz", {"subject_id": subject}),
        (f"/child/1/repeat/{topic}", {}),
    ]:
        assert client.post(path, data=data).status_code == 400
    assert 'data-recorder' not in client.get("/child/1/ask").text
    homework_page = client.get("/child/1/homework").text
    assert f'action="/homework/{homework}/discuss"' not in homework_page
    assert 'action="/child/1/quiz"' not in homework_page
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM quiz").fetchone()[0] == 0


def test_session_dictation_returns_a_draft_and_discards_the_recording(
    client, conn_factory, parent_login, child_login, monkeypatch,
):
    parent_login()
    with conn_factory() as conn:
        task = add_task(conn, 1, "Задача", NOW)
        session = start_session(conn, 1, task, NOW)
    calls = []

    def transcribe(path, *, timeout):
        assert path.is_file() and timeout == 60
        calls.append(path)
        return "Сначала складываю"

    monkeypatch.setattr("app.web.routes_tutor.transcribe", transcribe)
    path = f"/session/{session}/dictate"
    audio = {"file": ("note.wav", b"sample", "audio/wav")}
    assert client.post(path, files=audio).status_code == 400
    assert not calls
    child_login()
    assert client.post(path, files=audio).json() == {"text": "Сначала складываю"}
    assert len(calls) == 1 and not calls[0].exists()
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM message").fetchone()[0] == 0
        assert conn.execute("SELECT ok FROM feature_state WHERE name = 'voice'").fetchone()[0] == 1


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
        stamp = outline_identity_of(conn, row)
        current = add_chapter(conn, book, "Другая глава", "2")
        set_current_chapter(conn, book, current)
        assert client.post(
            f"/parent/textbooks/{book}/confirm-outline",
            data={"stamp": stamp}, follow_redirects=False,
        ).status_code == 409
        set_current_chapter(conn, book, chapter)
        review = client.get(f"/parent/textbooks/{book}/outline-review")
        assert "Оглавление и текущая глава проверены" in review.text
        assert "Новое оглавление ещё не прочитано" in review.text
        stamp = outline_identity_of(conn, row)
        client.post(f"/parent/textbooks/{book}/confirm-outline", data={"stamp": stamp})
        assert get_current_chapter(conn, book)["id"] == chapter


def test_edition_review_rebinds_preparation_without_rewriting_history(
    client, conn_factory, parent_login, tmp_path, monkeypatch,
):
    from app.textbooks.pdf import Piece
    from app.textbooks.store import _store_pieces, attach_file, compare_outlines, parse_file
    from app.tutor.preparation import preparation, review_chapter, save_preparation
    from tests.conftest import PDF_BYTES

    parent_login()
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(PDF_BYTES)
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        book = add_textbook(conn, subject, "Дроби")
        attach_file(conn, book, pdf, tmp_path / "files", NOW)
        with conn:
            _store_pieces(conn, book, [Piece("2", "Сложение дробей", "Старый текст", 3, 5)])
        old_chapter = conn.execute("SELECT id FROM chapter WHERE textbook_id = ?", (book,)).fetchone()[0]
        old_topic = ensure_topic(conn, subject, old_chapter)
        with conn:
            record_mastery(conn, 1, old_topic, correct=True, today=NOW.date())
        mark = add_mark(conn, 1, "2026-09-10", "test", text="Дроби", moment=NOW)
        save_preparation(conn, 1, mark, subject, [old_chapter], NOW)
        review_chapter(conn, 1, mark, old_chapter, NOW)

        latest = attach_file(conn, book, pdf, tmp_path / "files", NOW)
        _, [retained] = preparation(conn, 1, mark)
        assert retained["id"] == old_chapter and retained["reviewed_at"] == NOW.isoformat()
        assert retained["outline_blocked"]

        task = add_task(conn, 1, "Задача по прежнему изданию", NOW, subject_id=subject, chapter_id=old_chapter)
        monkeypatch.setattr("app.textbooks.pdf.read_pages", lambda path: ["страница"] * 9)
        monkeypatch.setattr("app.textbooks.pdf.split_into_chapters", lambda pages: [
            Piece("4", "Сложение дробей", "Новый текст", 7, 9),
            Piece("5", "Вычитание дробей", "Другой текст", 9, 9),
        ])
        parse_file(conn, book, NOW, source=pdf, expected_path=latest)

        row = conn.execute("SELECT * FROM textbook WHERE id = ?", (book,)).fetchone()
        review = compare_outlines(conn, row)
        [match] = review["comparisons"]
        new_chapter = match["match"]["id"]
        assert new_chapter != old_chapter
        url = f"/parent/textbooks/{book}/outline-review"
        screen = client.get(url).text
        assert "§ 2 · Сложение дробей · листы 3–5" in screen
        assert "§ 4 · Сложение дробей · листы 7–9" in screen
        assert "Контрольная 2026-09-10 · Дроби · повторено" in screen
        assert "Предложенное соответствие" in screen
        wrong_chapter = next(chapter["id"] for chapter in review["added"])
        answer = client.post(
            url + "/map",
            data={"snapshot_id": match["old"]["id"], "chapter_id": wrong_chapter, "stamp": review["stamp"]},
            follow_redirects=False,
        )
        assert answer.status_code == 303
        review = compare_outlines(conn, row)
        answer = client.post(
            url + "/map",
            data={"snapshot_id": match["old"]["id"], "chapter_id": new_chapter, "stamp": review["stamp"]},
            follow_redirects=False,
        )
        assert answer.status_code == 303
        _, [retained] = preparation(conn, 1, mark)
        assert retained["id"] == old_chapter
        stamp = compare_outlines(conn, row)["stamp"]
        answer = client.post(
            f"/parent/textbooks/{book}/confirm-outline", data={"stamp": stamp}, follow_redirects=False,
        )
        assert answer.status_code == 303
        _, [moved] = preparation(conn, 1, mark)
        assert moved["id"] == new_chapter and moved["reviewed_at"] == NOW.isoformat()
        assert moved["level"] == "shaky"
        assert conn.execute("SELECT chapter_id FROM task WHERE id = ?", (task,)).fetchone()[0] == old_chapter
        assert conn.execute("SELECT outline_retired FROM chapter WHERE id = ?", (old_chapter,)).fetchone()[0] == 1
        assert conn.execute("SELECT outline_retired FROM chapter WHERE id = ?", (wrong_chapter,)).fetchone()[0] == 0


def test_empty_chosen_year_is_explained_without_hiding_old_homework(client, conn_factory, parent_login):
    parent_login()
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        add_homework(conn, 1, subject, "2027-09-10", "Старая домашка", NOW)
        conn.execute("UPDATE child SET active_year = 2027 WHERE id = 1")
        conn.commit()
    assert "Выбран 2027/28 год" in client.get("/parent/child/1").text
    assert "Старая домашка" in client.get("/child/1/homework").text
