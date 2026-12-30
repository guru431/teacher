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

from app.clock import day_starts_at, local_day

WEEKLY_FAMILY_GOAL = 5
POINTS_PER_SOLVED = 10
# Самоотчёт «я решил сам» — полезное действие, но не измеренный результат:
# сверки не было, эталон мог отсутствовать вовсе. Очки за него меньше, и на
# экране родителя он показывается отдельной строкой, а не в одной куче с
# проверенными решениями.
POINTS_PER_SELF_REPORT = 3
POINTS_PER_PRACTICE = 3
LEVEL_STEP = 50


@dataclass(frozen=True)
class Standing:
    streak: int
    """Сколько дней подряд занимались — до сегодняшнего включительно."""

    solved: int
    """Разборы, где ответ сошёлся с эталоном."""

    self_reported: int
    """Разборы, закрытые кнопкой «я решил сам», без сверки."""

    practice: int
    points: int
    level: int
    family_done: int
    family_goal: int


def _active_days(conn: sqlite3.Connection, child_id: int, until: date) -> set[str]:
    """Дни, в которые ребёнок занимался, — по местному календарю семьи.

    Учебное действие — это реплика в разборе, законченный разбор, решённое
    похожее задание или ответ на вопрос теста. Прежде считались только даты
    НАЧАЛА разборов, и счёт расходился с делом в обе стороны: открытый и
    брошенный пустой разбор давал день активности, а вечер, проведённый за
    тестами и практикой, не давал ни одного.

    День считается разбором метки, а не `substr(started_at, 1, 10)`: срез
    отдаёт день UTC, и разбор, начатый в 00:30 понедельника по Москве, попадал
    в воскресенье — серия рвалась там, где ребёнок занимался два дня подряд.
    """
    # Граница строгая: «раньше начала суток, следующих за `until`». С `<=`
    # действие ровно в полночь попадало бы в отрезок лишним днём.
    edge = day_starts_at(until + timedelta(days=1))
    stamps = conn.execute(
        "SELECT m.created_at AS at FROM message m JOIN session s ON s.id = m.session_id"
        " WHERE s.child_id = ? AND m.role = 'child' AND m.created_at < ?"
        " UNION ALL"
        " SELECT s.ended_at FROM session s"
        " WHERE s.child_id = ? AND s.ended_at IS NOT NULL AND s.ended_at < ?",
        (child_id, edge, child_id, edge),
    )
    days = {local_day(row["at"]) for row in stamps}

    # У практики и теста в базе лежит уже местный день (их пишет `local_today`),
    # переводить его из UTC не нужно и нельзя.
    limit = until.isoformat()
    answered = conn.execute(
        "SELECT d.day FROM practice_active_day d JOIN practice_item p ON p.id = d.item_id"
        " JOIN task t ON t.id = p.task_id WHERE t.child_id = ? AND d.day <= ?"
        " UNION ALL"
        " SELECT qi.answered_at FROM quiz_item qi JOIN quiz q ON q.id = qi.quiz_id"
        " WHERE q.child_id = ? AND qi.correct IS NOT NULL AND qi.answered_at <= ?",
        (child_id, limit, child_id, limit),
    )
    return days | {row["day"] for row in answered}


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
    # Оба счётчика называют свой источник прямо. Прежде `told` считался как
    # «всё, что не `checked`», и в «отмечено самим» попадали и решение,
    # подтверждённое взрослым (`parent`), и отсутствующий источник (NULL): за
    # родительскую отметку начислялись очки самоотчёта, а на экране она
    # подписывалась самоотчётом ребёнка. `parent` и NULL теперь не входят ни в
    # один счётчик — это не то, что ребёнок сделал сам, и не измеренный
    # результат.
    outcomes = conn.execute(
        "SELECT COALESCE(SUM(outcome_source = 'checked'), 0) AS checked,"
        " COALESCE(SUM(outcome_source = 'self_report'), 0) AS told"
        " FROM session WHERE child_id = ? AND outcome = 'solved'",
        (child_id,),
    ).fetchone()
    practice = conn.execute(
        "SELECT COUNT(*) FROM practice_item p JOIN task t ON t.id = p.task_id"
        " WHERE t.child_id = ? AND p.correct = 1",
        (child_id,),
    ).fetchone()[0]

    # Общая цель семьи на неделю — сумма по всем детям, а не личный зачёт.
    # Считается по ЗАВЕРШЕНИЮ, а не по началу разбора: задача, начатая в
    # воскресенье и решённая в понедельник, — это понедельничное дело, а
    # прежний счёт по `started_at` не засчитывал её ни в одну из недель.
    # Граница недели — момент местной полуночи понедельника.
    monday = today - timedelta(days=today.isoweekday() - 1)
    family_done = conn.execute(
        "SELECT COUNT(*) FROM session WHERE outcome = 'solved'"
        " AND outcome_source IN ('checked', 'self_report') AND ended_at >= ? AND ended_at < ?",
        (day_starts_at(monday), day_starts_at(monday + timedelta(days=7))),
    ).fetchone()[0]

    points = (
        outcomes["checked"] * POINTS_PER_SOLVED
        + outcomes["told"] * POINTS_PER_SELF_REPORT
        + practice * POINTS_PER_PRACTICE
    )
    return Standing(
        streak=streak_of(conn, child_id, today),
        solved=int(outcomes["checked"]),
        self_reported=int(outcomes["told"]),
        practice=practice,
        points=points,
        level=points // LEVEL_STEP + 1,
        family_done=family_done,
        family_goal=WEEKLY_FAMILY_GOAL,
    )
