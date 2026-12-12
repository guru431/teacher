"""Подготовка к одной контрольной. Просмотр не вызывает модель."""

import sqlite3
from datetime import date, datetime

from app.errors import Invalid, NotFound
from app.tutor.store import own_chapter, own_subject


def test_mark(conn: sqlite3.Connection, child_id: int, mark_id: int) -> dict:
    mark = conn.execute(
        "SELECT m.*, s.subject_id FROM lesson_mark m LEFT JOIN schedule_slot s ON s.id = m.slot_id"
        " WHERE m.id = ? AND m.child_id = ? AND m.kind = 'test'", (mark_id, child_id),
    ).fetchone()
    if mark is None:
        raise NotFound("Такой контрольной нет.")
    result = dict(mark)
    result.update(effective_date=mark["date"], cancelled=False)
    if mark["slot_id"]:
        change = conn.execute(
            "SELECT * FROM schedule_override WHERE child_id = ? AND slot_id = ? AND date = ?",
            (child_id, mark["slot_id"], mark["date"]),
        ).fetchone()
        if change:
            result["cancelled"] = change["action"] == "cancelled"
            result["effective_date"] = change["new_date"] or mark["date"]
            result["subject_id"] = change["new_subject_id"] or mark["subject_id"]
    return result


def save_preparation(conn: sqlite3.Connection, child_id: int, mark_id: int,
                     subject_id: int, chapters: list[int], moment: datetime) -> int:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        mark = test_mark(conn, child_id, mark_id)
        own_subject(conn, child_id, subject_id)
        if mark["cancelled"]:
            raise Invalid("Урок отменён — подготовка приостановлена.")
        if mark["subject_id"] and mark["subject_id"] != subject_id:
            raise Invalid("Выберите предмет этой контрольной.")
        selected = set(chapters)
        if not selected or len(selected) > 20:
            raise Invalid("Выберите от одной до двадцати глав.")
        for chapter_id in selected:
            chapter = own_chapter(conn, subject_id, chapter_id)
            book = conn.execute("SELECT subject_id, kind, outline_needs_review FROM textbook WHERE id = ?", (chapter["textbook_id"],)).fetchone()
            if book["subject_id"] != subject_id or book["kind"] != "textbook":
                raise Invalid("Все главы должны быть из учебников выбранного предмета.")
            if book["outline_needs_review"]:
                raise Invalid("Сначала родителю нужно сверить оглавление нового издания.")
            if chapter["outline_retired"]:
                raise Invalid("Выберите действующую главу из нового оглавления.")
        conn.execute(
            "INSERT INTO preparation (mark_id, subject_id, created_at) VALUES (?, ?, ?)"
            " ON CONFLICT(mark_id) DO UPDATE SET subject_id = excluded.subject_id",
            (mark_id, subject_id, moment.isoformat()),
        )
        plan_id = conn.execute("SELECT id FROM preparation WHERE mark_id = ?", (mark_id,)).fetchone()[0]
        for row in conn.execute("SELECT chapter_id FROM preparation_chapter WHERE preparation_id = ?", (plan_id,)).fetchall():
            if row[0] not in selected:
                conn.execute("DELETE FROM preparation_chapter WHERE preparation_id = ? AND chapter_id = ?", (plan_id, row[0]))
        conn.executemany("INSERT OR IGNORE INTO preparation_chapter (preparation_id, chapter_id) VALUES (?, ?)", [(plan_id, chapter_id) for chapter_id in selected])
    return plan_id


def preparation(conn: sqlite3.Connection, child_id: int, mark_id: int) -> tuple:
    test_mark(conn, child_id, mark_id)
    plan = conn.execute("SELECT * FROM preparation WHERE mark_id = ?", (mark_id,)).fetchone()
    if plan is None:
        return None, []
    chapters = list(conn.execute(
        "WITH results AS ("
        " SELECT q.id, q.chapter_id, COUNT(*) AS questions,"
        " SUM(qi.answered_at IS NOT NULL OR qi.correct IS NOT NULL) AS answered"
        " FROM quiz q JOIN quiz_item qi ON qi.quiz_id = q.id"
        " WHERE q.child_id = ? AND q.created_at >= ? GROUP BY q.id"
        "), resumable AS ("
        " SELECT *, row_number() OVER (PARTITION BY chapter_id ORDER BY id DESC) AS position"
        " FROM results WHERE answered < questions"
        ")"
        " SELECT ch.id, ch.title, b.title AS book_title, pc.reviewed_at, m.level, m.due_date,"
        " b.outline_needs_review OR ch.outline_retired AS outline_blocked,"
        " r.id AS resume_quiz, r.answered AS resume_answered, r.questions AS resume_questions,"
        " (SELECT COUNT(*) FROM results WHERE chapter_id = ch.id AND answered = questions) AS tests_done"
        " FROM preparation_chapter pc JOIN chapter ch ON ch.id = pc.chapter_id"
        " JOIN textbook b ON b.id = ch.textbook_id LEFT JOIN topic t ON t.chapter_id = ch.id"
        " LEFT JOIN mastery m ON m.topic_id = t.id AND m.child_id = ?"
        " LEFT JOIN resumable r ON r.chapter_id = ch.id AND r.position = 1"
        " WHERE pc.preparation_id = ? ORDER BY ch.id",
        (child_id, plan["created_at"], child_id, plan["id"]),
    ))
    return plan, chapters


def preparable_chapter(conn: sqlite3.Connection, child_id: int, mark_id: int,
                       chapter_id: int | None, *, subject_id: int | None = None) -> None:
    mark = test_mark(conn, child_id, mark_id)
    if mark["cancelled"]:
        raise Invalid("Урок отменён — подготовка приостановлена.")
    planned = conn.execute(
        "SELECT p.subject_id, b.outline_needs_review, ch.outline_retired"
        " FROM preparation p JOIN preparation_chapter c ON c.preparation_id = p.id"
        " JOIN chapter ch ON ch.id = c.chapter_id JOIN textbook b ON b.id = ch.textbook_id"
        " WHERE p.mark_id = ? AND c.chapter_id = ?",
        (mark_id, chapter_id),
    ).fetchone()
    if planned is None:
        raise NotFound("Такой главы в подготовке нет.")
    if any(candidate is not None and candidate != planned["subject_id"]
           for candidate in (mark["subject_id"], subject_id)):
        raise Invalid("У контрольной новый предмет. Сначала обновите план подготовки.")
    if planned["outline_needs_review"] or planned["outline_retired"]:
        raise Invalid("Сначала родителю нужно сверить оглавление нового издания.")


def review_chapter(conn: sqlite3.Connection, child_id: int, mark_id: int,
                   chapter_id: int, moment: datetime) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        preparable_chapter(conn, child_id, mark_id, chapter_id)
        updated = conn.execute(
            "UPDATE preparation_chapter SET reviewed_at = ? WHERE chapter_id = ?"
            " AND preparation_id = (SELECT id FROM preparation WHERE mark_id = ?)",
            (moment.isoformat(), chapter_id, mark_id),
        )
        if updated.rowcount != 1:
            raise NotFound("Такой главы в подготовке нет.")


def upcoming_tests(conn: sqlite3.Connection, child_id: int, today: date) -> list[dict]:
    result = []
    for row in conn.execute("SELECT id FROM lesson_mark WHERE child_id = ? AND kind = 'test'", (child_id,)):
        mark = test_mark(conn, child_id, row["id"])
        days = (date.fromisoformat(mark["effective_date"]) - today).days
        if not mark["cancelled"] and 0 <= days <= 14:
            result.append({**mark, "days_left": days})
    return sorted(result, key=lambda mark: (mark["effective_date"], mark["id"]))
