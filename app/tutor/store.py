"""Разбор задачи: задачи, сессии, реплики, похожие задания, мастерство.

Календарь и модель приходят снаружи (`moment`, `conn`): здесь только правила
хранения, чтобы разбор можно было проверить тестом без обращения к Ollama.
"""

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.clock import local_date
from app.errors import Invalid, NotFound
from app.llm import LLMUnavailable, ask
from app.tutor import dialog, guard, numbers
from app.validation import clean_multiline_text

log = logging.getLogger("teacher.tutor")

TASK_TEXT_MAX = 2000
ANSWER_MAX = 200
# Сколько раз можно ответить наугад, прежде чем помощник попросит рассказать
# ход решения. Без границы проверка ответа превращается в перебор: сверка
# бесплатная и мгновенная, и подобрать двузначное число — минута работы.
ANSWER_ATTEMPTS_MAX = 5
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


SOLVE = (
    "Реши школьную задачу и верни ТОЛЬКО итоговый ответ — число или короткую"
    " фразу, без хода решения, без пояснений и без единиц, если их нет в"
    " вопросе. Если задача не решается однозначно, ответь одним словом:"
    " неизвестно.\n\nЗадача: "
)
# Что модель отвечает, когда решить не смогла. Такой «ответ» хуже отсутствия:
# сверка объявила бы неверным любое решение ребёнка.
_NOT_SOLVED = ("неизвестно", "не знаю", "нет ответа", "unknown")


def solve(conn: sqlite3.Connection, task_id: int) -> str | None:
    """Найти эталонный ответ задачи и запомнить его. Возвращает ответ или None.

    Отдельный вызов отдельной ролью, а не часть диалога: эталон нужен, чтобы
    сверять ответ ребёнка и чтобы стражу было с чем сравнивать реплику, — и он
    не попадает в контекст разбора вовсе. Того, чего в контексте нет, оттуда и
    не утечёт; это по-прежнему главная защита, а страж — второй замок.

    Модель может не ответить (Ollama лежит, лимит исчерпан) или честно сказать
    «неизвестно» — тогда эталона нет, и это не ошибка: разбор идёт как прежде,
    а «Проверить» отвечает, что сверять нечем.
    """
    task = conn.execute("SELECT text FROM task WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise NotFound("Такой задачи нет.")

    try:
        reply = ask(
            conn,
            "solver",
            [{"role": "user", "content": SOLVE + task["text"]}],
            temperature=0.0,
            max_tokens=120,
        )
    except LLMUnavailable:
        log.info("solver: эталон не получен, разбор идёт без сверки")
        return None

    answer = " ".join(reply.text.split())[:ANSWER_MAX]
    if not answer or answer.casefold().rstrip(".!") in _NOT_SOLVED:
        return None
    conn.execute("UPDATE task SET answer = ? WHERE id = ?", (answer, task_id))
    conn.commit()
    return answer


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


NO_REFERENCE = (
    "Эталона у меня для этой задачи нет, так что сверить не с чем. Расскажи,"
    " как ты получил такой ответ, — по ходу решения сразу видно, сходится ли."
)
UNREADABLE = "Не понял запись. Напиши ответ числом — например, 15 или 1,5."
RIGHT = "Верно! И это ты решил сам."
WRONG = (
    "Пока не сходится. Прикинь примерно, каким должен быть ответ, и проверь"
    " последний шаг — где именно расходится?"
)
ENOUGH_GUESSING = (
    "Мы перебрали уже много вариантов. Давай не угадывать: расскажи, как ты"
    " считал, и найдём место, где сбилось."
)


def reopen_with_parent(
    conn: sqlite3.Connection, session_id: int, child_id: int, note: str, moment: datetime
) -> None:
    """Взрослый пишет в разбор и открывает его заново.

    «Застрял» становится приостановкой, а не концом: ребёнок возвращается к
    тому же разбору со всей историей, а реплика родителя стоит в ней наравне с
    подсказками помощника — видно, где объяснил человек, а где модель.
    """
    session_of(conn, session_id, child_id)
    _remember(conn, session_id, "parent", clean_multiline_text(
        note, field="Сообщение", max_length=1000
    ), moment)
    conn.execute(
        "UPDATE session SET ended_at = NULL, outcome = NULL WHERE id = ?", (session_id,)
    )
    conn.commit()


def waiting_for_an_adult(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Разборы, из которых ребёнок позвал взрослого. Для экрана семьи.

    Без этого списка кнопка «позвать взрослого» звала в пустоту: ребёнок
    нажимал, видел «позови взрослого», а взрослый был на работе и не узнавал
    об этом никогда.
    """
    return list(
        conn.execute(
            "SELECT s.id, s.child_id, s.ended_at, c.name AS child_name,"
            " t.text AS task_text"
            " FROM session s JOIN child c ON c.id = s.child_id"
            " JOIN task t ON t.id = s.task_id"
            " WHERE s.outcome = 'gave_up' ORDER BY s.id DESC LIMIT 20"
        )
    )


def check_answer(
    conn: sqlite3.Connection, session_id: int, child_id: int, given: str, moment: datetime
) -> bool | None:
    """Сверить ответ ребёнка с эталоном. `None` — сверить нечем.

    Сверка идёт здесь, а не моделью: числа сравниваются как числа, и «1,5»
    равно «1.5». Модель для этого не нужна и ошибалась бы.

    Ответ всегда получает ответную реплику. Раньше её не было вовсе: кнопка
    «Проверить» добавляла в разбор «Мой ответ: 15» и молчала — ни «верно», ни
    «неверно», ни «сверять нечем». Реплика пишется от помощника, поэтому
    видна и ребёнку на экране, и родителю в истории.
    """
    session = session_of(conn, session_id, child_id)
    if session["ended_at"]:
        raise Invalid("Этот разбор уже закончен.")
    expected = session["task_answer"]
    _remember(conn, session_id, "child", f"Мой ответ: {given}", moment, stage=session["stage"])

    if not expected:
        _remember(conn, session_id, "helper", NO_REFERENCE, moment, stage=session["stage"])
        return None

    correct = numbers.same_answer(given, expected)
    if correct is None:
        _remember(conn, session_id, "helper", UNREADABLE, moment, stage=session["stage"])
        return None
    if correct:
        _remember(conn, session_id, "helper", RIGHT, moment, stage=session["stage"])
        finish(conn, session_id, child_id, "solved", moment)
        _score_topic(conn, session, correct=True, today=local_date(moment))
        return True

    _score_topic(conn, session, correct=False, today=local_date(moment))
    tried = conn.execute(
        "SELECT COUNT(*) FROM message WHERE session_id = ? AND role = 'child'"
        " AND content LIKE 'Мой ответ: %'",
        (session_id,),
    ).fetchone()[0]
    spoken = ENOUGH_GUESSING if tried >= ANSWER_ATTEMPTS_MAX else WRONG
    _remember(conn, session_id, "helper", spoken, moment, stage=session["stage"])
    return False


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


PRACTICE_ATTEMPTS_MAX = 3


def answer_practice(
    conn: sqlite3.Connection, item_id: int, child_id: int, given: str, today: date
) -> bool:
    """Ответ на похожее задание. Попытки считаются, тема идёт в мастерство.

    Попыток ограниченное число: сверка мгновенная и бесплатная, и без границы
    очки за практику набираются перебором, а не решением.
    """
    item = conn.execute(
        "SELECT p.*, t.child_id, t.subject_id, t.chapter_id"
        " FROM practice_item p JOIN task t ON t.id = p.task_id WHERE p.id = ?",
        (item_id,),
    ).fetchone()
    if item is None or item["child_id"] != child_id:
        raise NotFound("Такого задания нет.")
    if item["correct"] == 1:
        raise Invalid("Это задание уже решено.")
    if item["attempts"] >= PRACTICE_ATTEMPTS_MAX:
        raise Invalid(
            "Попытки по этому заданию закончились. Разбери его с помощником —"
            " перебором ответ не выучивается."
        )

    correct = numbers.same_answer(given, item["answer"])
    if correct is None:
        raise Invalid(UNREADABLE)

    conn.execute(
        "UPDATE practice_item SET given = ?, correct = ?, attempts = attempts + 1"
        " WHERE id = ?",
        (given.strip()[:ANSWER_MAX], int(correct), item_id),
    )
    conn.commit()
    _score_topic(conn, item, correct=correct, today=today)
    return correct


def ensure_topic(
    conn: sqlite3.Connection, subject_id: int | None, chapter_id: int | None
) -> int | None:
    """Тема, к которой относится задача: найти или завести. `None` — темы нет.

    Тема — это отмеченная глава учебника, а не отдельная сущность, которую
    родитель заводит руками: главы уже есть, они уже привязаны к предмету, и
    именно из текущей главы помощник берёт тему недели. Отдельный справочник
    тем пришлось бы наполнять вручную — а таблица `topic` ровно потому и
    пустовала всё время, что заполнять её было некому.

    Задача без предмета темы не получает: «мастерство вообще», без привязки к
    предмету, ничего не измеряет и на экране родителя выглядит мусором.
    """
    if subject_id is None:
        return None

    name = "Общие задачи"
    if chapter_id is not None:
        chapter = conn.execute(
            "SELECT title FROM chapter WHERE id = ?", (chapter_id,)
        ).fetchone()
        if chapter is None:
            chapter_id = None
        else:
            name = chapter["title"]

    # Поиск и вставка — под одной блокировкой (`BEGIN IMMEDIATE`), как у
    # периодов расписания: у обычной транзакции SQLite не блокирует читателя, и
    # два одновременных ответа (планшет ребёнка и открытый экран родителя) оба
    # увидели бы «темы нет» и завели по своей. Мастерство разделилось бы на две
    # половины, и обе выглядели бы недоделанными. Уникальным индексом это не
    # выразить: `chapter_id` бывает NULL, а NULL в SQLite не равен NULL.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        found = conn.execute(
            "SELECT id FROM topic WHERE subject_id = ? AND chapter_id IS ?",
            (subject_id, chapter_id),
        ).fetchone()
        if found is not None:
            return int(found["id"])
        cursor = conn.execute(
            "INSERT INTO topic (subject_id, name, chapter_id) VALUES (?, ?, ?)",
            (subject_id, name[:200], chapter_id),
        )
    return int(cursor.lastrowid)


def _score_topic(
    conn: sqlite3.Connection, task: sqlite3.Row, *, correct: bool, today: date
) -> None:
    """Записать попытку в мастерство темы этой задачи. Молча, если темы нет.

    Строка `task` (или `session` с полями задачи) приходит целиком: и предмет,
    и глава, и ребёнок уже прочитаны тем, кто вызывает.
    """
    topic_id = ensure_topic(conn, task["subject_id"], task["chapter_id"])
    if topic_id is not None:
        update_mastery(conn, task["child_id"], topic_id, correct=correct, today=today)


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
