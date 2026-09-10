"""Домашние задания и тесты по пройденным темам.

Домашка живёт рядом с разбором, а не отдельным списком дел: из карточки
задания открывается диалог с помощником, и в дашборде видно не только «что
задали», но и как ребёнок с этим справился.
"""

import sqlite3
from datetime import date, datetime

from app.errors import Invalid, NotFound
from app.llm import LLMUnavailable, ask
from app.tutor import numbers
from app.tutor.store import UNREADABLE, _parse_items, ensure_topic, update_mastery
from app.validation import TITLE_MAX, clean_date, clean_multiline_text

HOMEWORK_TEXT_MAX = 2000


def add_homework(
    conn: sqlite3.Connection,
    child_id: int,
    subject_id: int,
    due_date: str | date,
    text: str,
    moment: datetime,
) -> int:
    cursor = conn.execute(
        "INSERT INTO homework (child_id, subject_id, due_date, text, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            child_id,
            subject_id,
            clean_date(due_date, field="Срок"),
            clean_multiline_text(text, field="Задание", max_length=HOMEWORK_TEXT_MAX),
            moment.isoformat(),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def list_homework(
    conn: sqlite3.Connection, child_id: int, *, only_open: bool = False
) -> list[sqlite3.Row]:
    """Задания по сроку. Просроченные не прячутся: невыполненное вчера — не «мимо»."""
    query = (
        "SELECT h.*, s.name AS subject_name FROM homework h"
        " JOIN subject s ON s.id = h.subject_id WHERE h.child_id = ?"
    )
    if only_open:
        query += " AND h.status = 'open'"
    return list(conn.execute(query + " ORDER BY h.due_date, h.id", (child_id,)))


def set_homework_status(
    conn: sqlite3.Connection, homework_id: int, child_id: int, status: str
) -> None:
    if status not in ("open", "done"):
        raise Invalid("Неизвестное состояние задания.")
    updated = conn.execute(
        "UPDATE homework SET status = ? WHERE id = ? AND child_id = ?",
        (status, homework_id, child_id),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого задания нет.")


def link_homework_to_task(
    conn: sqlite3.Connection, homework_id: int, child_id: int, task_id: int
) -> None:
    """Разбор, открытый из домашки, остаётся связан с ней — для дашборда."""
    updated = conn.execute(
        "UPDATE homework SET task_id = ? WHERE id = ? AND child_id = ?",
        (task_id, homework_id, child_id),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого задания нет.")


def make_quiz(
    conn: sqlite3.Connection,
    child_id: int,
    subject_id: int,
    moment: datetime,
    *,
    count: int = 5,
) -> int:
    """Тест по темам, которые проходят сейчас, а не по программе вообще.

    Темы берутся из отмеченной главы учебника: спрашивать пятиклассника о том,
    что будет в мае, бессмысленно, а «вообще по предмету» — это викторина, а не
    проверка понимания.
    """
    chapters = list(
        conn.execute(
            "SELECT ch.id, ch.title FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
            " WHERE b.subject_id = ? AND ch.is_current = 1",
            (subject_id,),
        )
    )
    subject = conn.execute(
        "SELECT name FROM subject WHERE id = ? AND child_id = ?", (subject_id, child_id)
    ).fetchone()
    if subject is None:
        raise NotFound("Такого предмета нет.")

    grade = conn.execute("SELECT grade FROM child WHERE id = ?", (child_id,)).fetchone()["grade"]
    topics = ", ".join(row["title"] for row in chapters) or subject["name"]
    prompt = (
        f"Составь {count} коротких вопросов для проверки понимания по теме «{topics}»"
        f" для ученика {grade} класса, предмет «{subject['name']}».\n"
        "Вопросы должны требовать одного короткого ответа — числа или слова.\n"
        'Ответь ТОЛЬКО массивом JSON вида [{"statement": "...", "answer": "..."}].'
    )
    try:
        reply = ask(conn, "quiz", [{"role": "user", "content": prompt}], max_tokens=900)
    except LLMUnavailable as error:
        raise Invalid("Помощник сейчас не отвечает — тест не составлен.") from error

    items = _parse_items(reply.text)[:count]
    if not items:
        raise Invalid("Не получилось составить тест. Попробуйте ещё раз.")

    # Тема вопросов — та же отмеченная глава, из которой они и составлены:
    # иначе результат теста некуда записать, и «Где буксует» оставалась пустой.
    topic_id = ensure_topic(conn, subject_id, chapters[0]["id"] if chapters else None)
    with conn:
        quiz_id = conn.execute(
            "INSERT INTO quiz (child_id, subject_id, created_at) VALUES (?, ?, ?)",
            (child_id, subject_id, moment.isoformat()),
        ).lastrowid
        for item in items:
            conn.execute(
                "INSERT INTO quiz_item (quiz_id, topic_id, statement, answer)"
                " VALUES (?, ?, ?, ?)",
                (
                    quiz_id,
                    topic_id,
                    item["statement"][:HOMEWORK_TEXT_MAX],
                    str(item.get("answer", ""))[:TITLE_MAX],
                ),
            )
    return int(quiz_id)


def quiz_items(conn: sqlite3.Connection, quiz_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT * FROM quiz_item WHERE quiz_id = ? ORDER BY id", (quiz_id,))
    )


def answer_quiz_item(
    conn: sqlite3.Connection, item_id: int, child_id: int, given: str, today: date
) -> bool:
    """Ответ на вопрос теста. Результат идёт в мастерство темы, если она есть."""
    item = conn.execute(
        "SELECT qi.*, q.child_id FROM quiz_item qi JOIN quiz q ON q.id = qi.quiz_id"
        " WHERE qi.id = ?",
        (item_id,),
    ).fetchone()
    if item is None or item["child_id"] != child_id:
        raise NotFound("Такого вопроса нет.")

    correct = numbers.same_answer(given, item["answer"])
    if correct is None:
        raise Invalid(UNREADABLE)
    conn.execute(
        "UPDATE quiz_item SET given = ?, correct = ? WHERE id = ?",
        (given.strip()[:TITLE_MAX], int(correct), item_id),
    )
    conn.commit()
    if item["topic_id"] is not None:
        update_mastery(conn, child_id, item["topic_id"], correct=correct, today=today)
    return correct


def quiz_score(conn: sqlite3.Connection, quiz_id: int) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(correct), 0) AS right_ones"
        " FROM quiz_item WHERE quiz_id = ?",
        (quiz_id,),
    ).fetchone()
    return int(row["right_ones"]), int(row["total"])
