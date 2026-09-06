"""Мотивация: спокойный режим и игровой, одни и те же события.

Оба режима читают одно и то же — разборы и решённые задания, — и различаются
только тем, что показывают. Соревнования детей между собой нет: задачи и
скорость первоклассника и пятиклассника несопоставимы, и рейтинг наказывал бы
младшего за возраст, а старшего — за помощь младшему. Вместо рейтинга —
семейная цель на неделю, общая для всех.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

WEEKLY_FAMILY_GOAL = 5
POINTS_PER_SOLVED = 10
POINTS_PER_PRACTICE = 3
LEVEL_STEP = 50


@dataclass(frozen=True)
class Standing:
    streak: int
    """Сколько дней подряд занимались — до сегодняшнего включительно."""

    solved: int
    practice: int
    points: int
    level: int
    family_done: int
    family_goal: int


def _active_days(conn: sqlite3.Connection, child_id: int, until: date) -> set[str]:
    rows = conn.execute(
        "SELECT DISTINCT substr(started_at, 1, 10) AS day FROM session"
        " WHERE child_id = ? AND substr(started_at, 1, 10) <= ?",
        (child_id, until.isoformat()),
    )
    return {row["day"] for row in rows}


def streak_of(conn: sqlite3.Connection, child_id: int, today: date) -> int:
    """Серия дней. Сегодняшний день без занятий её не обрывает.

    Иначе счётчик обнулялся бы каждое утро до первой задачи — и вместо
    поддержки работал бы упрёком.
    """
    days = _active_days(conn, child_id, today)
    if not days:
        return 0

    cursor = today if today.isoformat() in days else today - timedelta(days=1)
    streak = 0
    while cursor.isoformat() in days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def standing(conn: sqlite3.Connection, child_id: int, today: date) -> Standing:
    solved = conn.execute(
        "SELECT COUNT(*) FROM session WHERE child_id = ? AND outcome = 'solved'",
        (child_id,),
    ).fetchone()[0]
    practice = conn.execute(
        "SELECT COUNT(*) FROM practice_item p JOIN task t ON t.id = p.task_id"
        " WHERE t.child_id = ? AND p.correct = 1",
        (child_id,),
    ).fetchone()[0]

    # Общая цель семьи на неделю — сумма по всем детям, а не личный зачёт.
    monday = today - timedelta(days=today.isoweekday() - 1)
    family_done = conn.execute(
        "SELECT COUNT(*) FROM session WHERE outcome = 'solved'"
        " AND substr(started_at, 1, 10) >= ?",
        (monday.isoformat(),),
    ).fetchone()[0]

    points = solved * POINTS_PER_SOLVED + practice * POINTS_PER_PRACTICE
    return Standing(
        streak=streak_of(conn, child_id, today),
        solved=solved,
        practice=practice,
        points=points,
        level=points // LEVEL_STEP + 1,
        family_done=family_done,
        family_goal=WEEKLY_FAMILY_GOAL,
    )
