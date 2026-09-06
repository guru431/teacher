"""Разбор задачи: задачи, сессии, реплики, похожие задания, мастерство.

Календарь и модель приходят снаружи (`moment`, `conn`): здесь только правила
хранения, чтобы разбор можно было проверить тестом без обращения к Ollama.
"""

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.errors import Invalid, NotFound
from app.llm import LLMUnavailable, ask
from app.tutor import dialog, guard
from app.validation import clean_multiline_text

TASK_TEXT_MAX = 2000
ANSWER_MAX = 200
# Интервалы повторения в сутках по длине серии верных ответов. Ошибка не
# обнуляет прогресс, а возвращает тему в начало списка — иначе один промах
# стирает месяц работы, и ребёнок перестаёт пробовать.
INTERVALS = (1, 3, 7, 16, 35)


@dataclass(frozen=True)
class Turn:
    """Что показать на экране после хода: реплика помощника и ступень."""

    text: str
    stage: int
    verdict: str


def add_task(
    conn: sqlite3.Connection,
    child_id: int,
    text: str,
    moment: datetime,
    *,
    subject_id: int | None = None,
    chapter_id: int | None = None,
    answer: str | None = None,
    source: str = "text",
    image_path: str | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO task (child_id, subject_id, chapter_id, source, text, image_path,"
        " answer, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            child_id,
            subject_id,
            chapter_id,
            source,
            clean_multiline_text(text, field="Задача", max_length=TASK_TEXT_MAX),
            image_path,
            (answer or "").strip()[:ANSWER_MAX] or None,
            moment.isoformat(),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def start_session(
    conn: sqlite3.Connection, child_id: int, task_id: int, moment: datetime
) -> int:
    task = conn.execute(
        "SELECT child_id FROM task WHERE id = ?", (task_id,)
    ).fetchone()
    if task is None:
        raise NotFound("Такой задачи нет.")
    # Чужая задача — 404 снаружи: подтверждать её существование незачем.
    if task["child_id"] != child_id:
        raise NotFound("Такой задачи нет.")

    cursor = conn.execute(
        "INSERT INTO session (child_id, task_id, stage, started_at) VALUES (?, ?, 1, ?)",
        (child_id, task_id, moment.isoformat()),
    )
    conn.commit()
    return int(cursor.lastrowid)


def session_of(conn: sqlite3.Connection, session_id: int, child_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT s.*, t.text AS task_text, t.answer AS task_answer, t.chapter_id,"
        " t.subject_id, c.grade AS grade"
        " FROM session s JOIN task t ON t.id = s.task_id"
        " JOIN child c ON c.id = s.child_id"
        " WHERE s.id = ? AND s.child_id = ?",
        (session_id, child_id),
    ).fetchone()
    if row is None:
        raise NotFound("Такого разбора нет.")
    return row


def history(conn: sqlite3.Connection, session_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM message WHERE session_id = ? ORDER BY id", (session_id,)
        )
    )


def _remember(
    conn: sqlite3.Connection,
    session_id: int,
    role: str,
    content: str,
    moment: datetime,
    *,
    verdict: str = "clean",
    stage: int | None = None,
    model: str | None = None,
    tokens: int = 0,
) -> None:
    conn.execute(
        "INSERT INTO message (session_id, role, content, guard_verdict, stage, model,"
        " tokens, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, role, content, verdict, stage, model, tokens, moment.isoformat()),
    )
    conn.commit()


def hint(
    conn: sqlite3.Connection,
    session_id: int,
    child_id: int,
    moment: datetime,
    *,
    child_note: str | None = None,
    advance: bool = False,
) -> Turn:
    """Ход разбора: подсказка текущей (или следующей) ступени.

    `advance` — нажата «ещё подсказка»: ступень двигается явно, а не по
    догадке модели о том, что ребёнок понял.
    """
    session = session_of(conn, session_id, child_id)
    if session["ended_at"]:
        raise Invalid("Этот разбор уже закончен.")

    stage = dialog.next_stage(session["stage"]) if advance else session["stage"]
    if child_note:
        _remember(conn, session_id, "child", child_note, moment, stage=stage)

    chapter_text = None
    if session["chapter_id"]:
        chapter = conn.execute(
            "SELECT text FROM chapter WHERE id = ?", (session["chapter_id"],)
        ).fetchone()
        chapter_text = chapter["text"] if chapter else None

    request = dialog.build(
        stage=stage,
        grade=session["grade"],
        task_text=session["task_text"],
        history=[(row["role"], row["content"]) for row in history(conn, session_id)],
        chapter_text=chapter_text,
        child_note=child_note,
    )

    try:
        reply = ask(conn, "dialog", request.messages)
    except LLMUnavailable as error:
        _remember(
            conn, session_id, "helper", str(error), moment, verdict="error", stage=stage
        )
        conn.execute("UPDATE session SET stage = ? WHERE id = ?", (stage, session_id))
        conn.commit()
        return Turn(text=str(error), stage=stage, verdict="error")

    # Эталон в контекст не попадал; здесь — второй замок на случай, если модель
    # угадала ответ сама.
    shown, verdict = guard.screen(reply.text, session["task_answer"])
    _remember(
        conn,
        session_id,
        "helper",
        shown,
        moment,
        verdict=verdict,
        stage=stage,
        model=reply.model,
        tokens=reply.tokens_in + reply.tokens_out,
    )
    conn.execute("UPDATE session SET stage = ? WHERE id = ?", (stage, session_id))
    conn.commit()
    return Turn(text=shown, stage=stage, verdict=verdict)


def mark_confused(conn: sqlite3.Connection, session_id: int, child_id: int) -> None:
    """«Непонятно». Считается, чтобы родитель видел, где ребёнок буксует."""
    session_of(conn, session_id, child_id)
    conn.execute(
        "UPDATE session SET confusions = confusions + 1 WHERE id = ?", (session_id,)
    )
    conn.commit()


def finish(
    conn: sqlite3.Connection,
    session_id: int,
    child_id: int,
    outcome: str,
    moment: datetime,
) -> None:
    if outcome not in ("solved", "gave_up", "abandoned"):
        raise Invalid("Неизвестный исход разбора.")
    session_of(conn, session_id, child_id)
    conn.execute(
        "UPDATE session SET ended_at = ?, outcome = ? WHERE id = ?",
        (moment.isoformat(), outcome, session_id),
    )
    conn.commit()


def check_answer(
    conn: sqlite3.Connection, session_id: int, child_id: int, given: str, moment: datetime
) -> bool | None:
    """Сверить ответ ребёнка с эталоном. `None` — эталона нет, сверять нечем.

    Сверка идёт здесь, а не моделью: числа сравниваются как числа, и «1,5»
    равно «1.5». Модель для этого не нужна и ошибалась бы.
    """
    session = session_of(conn, session_id, child_id)
    expected = session["task_answer"]
    _remember(conn, session_id, "child", f"Мой ответ: {given}", moment, stage=session["stage"])
    if not expected:
        return None

    correct = _same_answer(given, expected)
    if correct:
        finish(conn, session_id, child_id, "solved", moment)
    return correct


def _same_answer(given: str, expected: str) -> bool:
    def numbers(text: str) -> list[float]:
        return [
            float(match.group().replace(",", "."))
            for match in re.finditer(r"-?\d+(?:[.,]\d+)?", text)
        ]

    mine, theirs = numbers(given), numbers(expected)
    if theirs:
        return mine[-1:] == theirs[-1:]
    return given.strip().casefold() == expected.strip().casefold()


def make_practice(
    conn: sqlite3.Connection, task_id: int, moment: datetime, *, count: int = 3
) -> list[sqlite3.Row]:
    """Похожие задания: те же правила, другие числа.

    Просим модель вернуть JSON — свободный текст пришлось бы разбирать
    регулярками, а он у каждой модели свой. Ответы здесь хранятся: они нужны
    для проверки и ребёнку не показываются.
    """
    task = conn.execute("SELECT text FROM task WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise NotFound("Такой задачи нет.")

    existing = list(
        conn.execute("SELECT * FROM practice_item WHERE task_id = ? ORDER BY difficulty", (task_id,))
    )
    if existing:
        return existing

    prompt = (
        "Составь ровно "
        f"{count} похожих задания к этой задаче, по нарастающей сложности, с ДРУГИМИ числами.\n"
        f"Задача: {task['text']}\n\n"
        'Ответь ТОЛЬКО массивом JSON вида '
        '[{"statement": "...", "answer": "...", "difficulty": 1}] без пояснений.'
    )
    try:
        reply = ask(conn, "practice", [{"role": "user", "content": prompt}], max_tokens=700)
    except LLMUnavailable:
        return []

    for item in _parse_items(reply.text)[:count]:
        conn.execute(
            "INSERT INTO practice_item (task_id, statement, answer, difficulty, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                task_id,
                item["statement"][:TASK_TEXT_MAX],
                str(item.get("answer", ""))[:ANSWER_MAX],
                min(max(int(item.get("difficulty", 1) or 1), 1), 3),
                moment.isoformat(),
            ),
        )
    conn.commit()
    return list(
        conn.execute("SELECT * FROM practice_item WHERE task_id = ? ORDER BY difficulty", (task_id,))
    )


def _parse_items(text: str) -> list[dict]:
    """Достать JSON-массив из ответа модели.

    Модель охотно добавляет «Вот задания:» и обрамляет ответ ```json — поэтому
    берётся кусок от первой «[» до последней «]», а не весь текст целиком.
    """
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end < start:
        return []
    try:
        items = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    return [item for item in items if isinstance(item, dict) and item.get("statement")]


def answer_practice(
    conn: sqlite3.Connection, item_id: int, child_id: int, given: str
) -> bool:
    item = conn.execute(
        "SELECT p.*, t.child_id FROM practice_item p JOIN task t ON t.id = p.task_id"
        " WHERE p.id = ?",
        (item_id,),
    ).fetchone()
    if item is None or item["child_id"] != child_id:
        raise NotFound("Такого задания нет.")

    correct = _same_answer(given, item["answer"])
    conn.execute(
        "UPDATE practice_item SET given = ?, correct = ? WHERE id = ?",
        (given.strip()[:ANSWER_MAX], int(correct), item_id),
    )
    conn.commit()
    return correct


def update_mastery(
    conn: sqlite3.Connection, child_id: int, topic_id: int, *, correct: bool, today: date
) -> None:
    """Интервальное повторение: успех отодвигает тему, ошибка приближает.

    Ошибка не обнуляет серию, а откатывает её на шаг: иначе один промах на
    хорошо знакомой теме возвращает её в ежедневную очередь и вытесняет то,
    что действительно шатко.
    """
    row = conn.execute(
        "SELECT streak FROM mastery WHERE child_id = ? AND topic_id = ?",
        (child_id, topic_id),
    ).fetchone()
    streak = (row["streak"] if row else 0) + 1 if correct else max((row["streak"] if row else 0) - 1, 0)
    level = "known" if streak >= 3 else ("shaky" if streak else "unknown")
    due = today + timedelta(days=INTERVALS[min(streak, len(INTERVALS) - 1)])

    conn.execute(
        "INSERT INTO mastery (child_id, topic_id, level, due_date, streak, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (child_id, topic_id) DO UPDATE SET level = excluded.level,"
        " due_date = excluded.due_date, streak = excluded.streak,"
        " updated_at = excluded.updated_at",
        (child_id, topic_id, level, due.isoformat(), streak, today.isoformat()),
    )
    conn.commit()


def due_topics(conn: sqlite3.Connection, child_id: int, today: date) -> list[sqlite3.Row]:
    """Темы на сегодняшнее пятиминутное повторение: шаткие и просроченные."""
    return list(
        conn.execute(
            "SELECT m.*, t.name AS topic_name, s.name AS subject_name"
            " FROM mastery m JOIN topic t ON t.id = m.topic_id"
            " JOIN subject s ON s.id = t.subject_id"
            " WHERE m.child_id = ? AND (m.due_date IS NULL OR m.due_date <= ?)"
            " ORDER BY m.level = 'known', m.due_date LIMIT 5",
            (child_id, today.isoformat()),
        )
    )


def recent_sessions(conn: sqlite3.Connection, child_id: int, limit: int = 20) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT s.*, t.text AS task_text,"
            " (SELECT COUNT(*) FROM message m WHERE m.session_id = s.id) AS turns,"
            " (SELECT COUNT(*) FROM message m WHERE m.session_id = s.id"
            "  AND m.guard_verdict = 'redacted') AS redacted"
            " FROM session s JOIN task t ON t.id = s.task_id"
            " WHERE s.child_id = ? ORDER BY s.id DESC LIMIT ?",
            (child_id, limit),
        )
    )
