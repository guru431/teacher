"""Регрессии подтверждённых замечаний ревью от 2026-11-15."""

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.errors import Invalid, NotFound
from app.profile.store import add_child, add_subject
from app.schedule.store import add_period, add_slot, move_lesson
from app.textbooks.store import add_chapter, add_textbook

NOW = datetime(2026, 9, 7, 10, tzinfo=UTC)
MONDAY = date(2026, 9, 7)


@pytest.fixture
def school(conn_factory):
    with conn_factory() as conn:
        add_child(conn, "Ученик", grade=5, login="pupil", password="test-password", now=NOW)
        subject = add_subject(conn, 1, "Математика", 2026)
        period = add_period(conn, 1, "Сентябрь", "2026-09-01", "2026-09-30", MONDAY)
        yield conn, subject, period


def test_slot_in_a_missing_period_is_not_found(school):
    conn, subject, _ = school
    with pytest.raises(NotFound, match="периода"):
        add_slot(conn, -1, 1, 1, subject)
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM schedule_slot").fetchone()[0] == 0


@pytest.mark.parametrize("changes", [
    {"new_date": ""}, {"new_time_from": ""}, {"new_time_to": ""}, {"new_room": "   "},
])
def test_empty_move_fields_cannot_create_a_noop_override(school, changes):
    conn, subject, period = school
    slot = add_slot(conn, period, 1, 1, subject)
    with pytest.raises(Invalid, match="куда переносится"):
        move_lesson(conn, 1, slot, MONDAY, **changes)
    assert conn.execute("SELECT COUNT(*) FROM schedule_override").fetchone()[0] == 0


def test_companion_confirmation_protects_the_edition_it_reads(
    school, conn_factory, monkeypatch
):
    from app.textbooks import store

    conn, subject, _ = school
    book = add_textbook(conn, subject, "Учебник")
    companion = add_textbook(conn, subject, "Тетрадь", kind="workbook")
    identity = store.identity_of

    def read_identity(row):
        with conn_factory() as competing:
            competing.execute("PRAGMA busy_timeout = 0")
            with competing, pytest.raises(sqlite3.OperationalError, match="locked"):
                competing.execute("UPDATE textbook SET edition = 'Другая' WHERE id = ?", (book,))
        return identity(row)

    monkeypatch.setattr(store, "identity_of", read_identity)
    store.confirm_companion(conn, companion, book, "подтверждено родителем")
    monkeypatch.setattr(store, "identity_of", identity)
    assert not store.companion_state(conn, conn.execute(
        "SELECT * FROM textbook WHERE id = ?", (companion,)
    ).fetchone())["stale"]


@pytest.mark.parametrize("failure", ["page", "status"])
def test_pdf_parse_rolls_back_chapters_pages_and_status(school, monkeypatch, tmp_path, failure):
    from app.textbooks import store

    conn, subject, _ = school
    book = add_textbook(conn, subject, "Учебник")
    chapter = add_chapter(conn, book, "Раздел", number="1")
    with conn:
        conn.execute("UPDATE textbook SET file_path = 'book.pdf' WHERE id = ?", (book,))
        conn.execute("UPDATE chapter SET text = 'Прежний текст' WHERE id = ?", (chapter,))
        conn.execute(
            "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, 1, 'Прежняя страница', ?)",
            (book, NOW.isoformat()),
        )
    old_book = tuple(conn.execute("SELECT * FROM textbook WHERE id = ?", (book,)).fetchone())
    monkeypatch.setattr("app.textbooks.pdf.read_pages", lambda path: ["Новая страница"])
    monkeypatch.setattr("app.textbooks.pdf.split_into_chapters", lambda pages: [
        SimpleNamespace(number="1", title="Раздел", text="Новый текст", page_from=1, page_to=1)
    ])
    operation = "INSERT ON book_page" if failure == "page" else "UPDATE OF parse_status ON textbook"
    conn.execute(
        f"CREATE TEMP TRIGGER refuse_parse BEFORE {operation}"
        " BEGIN SELECT RAISE(ABORT, 'parse write failed'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="parse write failed"):
        store.parse_file(conn, book, NOW, source=tmp_path / "mocked.pdf", expected_path=Path("book.pdf"))
    assert not conn.in_transaction
    assert conn.execute("SELECT text FROM chapter WHERE id = ?", (chapter,)).fetchone()[0] == "Прежний текст"
    assert conn.execute("SELECT text FROM book_page WHERE textbook_id = ?", (book,)).fetchone()[0] == "Прежняя страница"
    assert tuple(conn.execute("SELECT * FROM textbook WHERE id = ?", (book,)).fetchone()) == old_book


def test_ocr_finalization_rolls_back_chapters_when_status_write_fails(school, monkeypatch):
    from app.textbooks.ocr import recognise

    conn, subject, _ = school
    book = add_textbook(conn, subject, "Учебник")
    chapter = add_chapter(conn, book, "Раздел", number="1")
    with conn:
        conn.execute("UPDATE textbook SET file_path = 'book.pdf' WHERE id = ?", (book,))
        conn.execute("UPDATE chapter SET text = 'Прежний текст' WHERE id = ?", (chapter,))
        conn.execute(
            "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, 1, 'Страница', ?)",
            (book, NOW.isoformat()),
        )
    monkeypatch.setattr("app.textbooks.ocr.total_pages", lambda path: 1)
    monkeypatch.setattr("app.textbooks.pdf.split_into_chapters", lambda pages, **kwargs: [
        SimpleNamespace(number="1", title="Раздел", text="Новый текст", page_from=1, page_to=1)
    ])
    conn.execute(
        "CREATE TEMP TRIGGER refuse_ocr_status BEFORE UPDATE OF parse_status ON textbook"
        " WHEN NEW.parse_status = 'done' BEGIN SELECT RAISE(ABORT, 'status write failed'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="status write failed"):
        recognise(conn, book)
    assert not conn.in_transaction
    assert conn.execute("SELECT text FROM chapter WHERE id = ?", (chapter,)).fetchone()[0] == "Прежний текст"
    assert conn.execute("SELECT COUNT(*) FROM book_page WHERE textbook_id = ?", (book,)).fetchone()[0] == 1
    assert tuple(conn.execute(
        "SELECT parse_status, parse_error, pages_read FROM textbook WHERE id = ?", (book,)
    ).fetchone()) == ("failed", "interrupted", 1)
    conn.execute("DROP TRIGGER refuse_ocr_status")
    assert recognise(conn, book) == 1
    assert conn.execute("SELECT parse_status FROM textbook WHERE id = ?", (book,)).fetchone()[0] == "done"


def test_deleting_a_subject_removes_its_slot_and_cancellation_together(school):
    from app.deletion import delete_record
    from app.schedule.store import add_lesson, cancel_lesson, day_schedule

    conn, subject, period = school
    other = add_subject(conn, 1, "Русский язык", 2026)
    slot = add_slot(conn, period, 1, 1, subject)
    cancel_lesson(conn, 1, slot, MONDAY)
    add_lesson(conn, 1, MONDAY, new_subject_id=other, new_lesson_no=1)
    delete_record(conn, "subject", subject, NOW)
    assert conn.execute("SELECT COUNT(*) FROM schedule_slot WHERE id = ?", (slot,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM schedule_override WHERE slot_id = ?", (slot,)).fetchone()[0] == 0
    assert len(day_schedule(conn, 1, MONDAY, with_cancelled=False)) == 1


def test_attachment_insert_respects_the_batch_transaction(school):
    from app.tutor.store import add_task
    from app.vision.store import add_attachment

    conn, _, _ = school
    task = add_task(conn, 1, "Задача", NOW)
    with pytest.raises(RuntimeError, match="batch failed"), conn:
        add_attachment(conn, task, kind="document", filename="one.txt", text="текст", path=None, moment=NOW)
        raise RuntimeError("batch failed")
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM attachment WHERE task_id = ?", (task,)).fetchone()[0] == 0


@pytest.mark.parametrize(("created", "expired"), [
    ("2026-09-07 09:59:59", False),
    ("2026-09-07T08:59:59-01:00", False),
    ("2026-09-07T12:00:00+03:00", True),
])
def test_missing_file_grace_period_compares_instants(conn_factory, tmp_path, created, expired):
    from app.deletion import erase_pending

    with conn_factory() as conn:
        with conn:
            conn.execute("INSERT INTO pending_file_delete (path, created_at) VALUES (?, ?)", (
                str(tmp_path / "not-written-yet.jpg"), created,
            ))
        assert erase_pending(conn, NOW) == int(expired)
        assert conn.execute("SELECT COUNT(*) FROM pending_file_delete").fetchone()[0] == int(not expired)


def test_referer_rewriting_stays_inside_the_catalogue():
    from app.books.search import _page_beside

    assert _page_beside("https://b.co.uk/file.pdf", "https://a.co.uk/book") == "https://a.co.uk/book"
    assert _page_beside("https://so.11klasov.net/file.pdf", "https://11klasov.net/book") == "https://so.11klasov.net/book"


@pytest.mark.parametrize("second_download_works", [False, True])
def test_failed_candidate_download_keeps_the_next_candidate(
    client, parent_login, conn_factory, monkeypatch, second_download_works
):
    from app.books.search import Candidate, Look

    parent_login()
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        book = add_textbook(conn, subject, "Математика", isbn="978-5-09-102538-5")
    candidates = [Candidate(title=f"Часть {number}", url=f"https://11klasov.net/{number}.html") for number in (1, 2)]
    monkeypatch.setattr("app.web.routes_parent.find", lambda *args: candidates)
    monkeypatch.setattr("app.web.routes_parent.look_at", lambda url, isbn: Look(
        file_urls=(url + ".pdf",), isbn_matches=True,
    ))
    attempts = []

    def download(conn, book, url, root, moment, *, page_url):
        attempts.append(url)
        if len(attempts) == 1 or not second_download_works:
            raise Invalid("Файл не скачался.")

    monkeypatch.setattr("app.web.routes_parent.attach_from_url", download)
    response = client.post(f"/parent/books/{book}/find", data={"child_id": 1}, follow_redirects=False)
    assert len(attempts) == 2
    if second_download_works:
        assert response.status_code == 303
    else:
        assert response.status_code == 200
        assert all(candidate.title in response.text for candidate in candidates)
