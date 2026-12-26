"""Домашние задания и тесты по пройденным темам.

Домашка живёт рядом с разбором, а не отдельным списком дел: из карточки
задания открывается диалог с помощником, и в дашборде видно не только «что
задали», но и как ребёнок с этим справился.
"""

import sqlite3
from datetime import date, datetime

from app.errors import Invalid, NotFound
from app.llm import LLMUnavailable, ask
from app.tutor import excerpt, numbers
from app.tutor.store import (
    UNREADABLE,
    _ensure_topic,
    _parse_items,
    add_task,
    can_check,
    chapter_for_context,
    own_subject,
    record_mastery,
    topic_of,
)
from app.validation import TITLE_MAX, clean_date, clean_multiline_text

HOMEWORK_TEXT_MAX = 2000
HOMEWORK_STATES = ("open", "done", "cancelled")
# Столько текста главы уходит в запрос теста. Целая глава распознанного
# учебника — это десятки тысяч знаков, и локальная модель на 12B столько не
# держит; куски берутся по всей главе (`app.tutor.excerpt.spread`), а не её
# началом, и это прямо сказано на экране.
CHAPTER_EXCERPT_MAX = 3000


def add_homework(
    conn: sqlite3.Connection,
    child_id: int,
    subject_id: int,
    due_date: str | date,
    text: str,
    moment: datetime,
) -> int:
    # Предмет проверяется на принадлежность ребёнку: внешний ключ подтверждает
    # только существование, и подставленный в форму чужой `subject_id` выводил
    # название чужого предмета на собственный экран домашки.
    own_subject(conn, child_id, subject_id)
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


def update_homework(
    conn: sqlite3.Connection,
    homework_id: int,
    child_id: int,
    due_date: str | date,
    text: str,
) -> None:
    """Поправить срок и текст задания.

    Опечатку в сроке и «учитель перенёс на среду» нечем было исправить штатной
    формой: задание заводилось один раз и жило как есть.

    Изменённое УСЛОВИЕ отвязывает задание от прежнего разбора. Тот разбор не
    удаляется — он остаётся в истории ребёнка со своим (прежним) условием, — но
    «Разобрать» после правки открывает новую задачу с новым текстом. Прежде
    `task_id` сохранялся, и правка «2+2» на «3+3» молча возвращала ребёнка в
    разбор старого условия: кнопка обещала разобрать то, что написано в
    задании, а показывала другое. Правка одного срока связь не рвёт — условие
    то же самое.
    """
    fresh = clean_multiline_text(text, field="Задание", max_length=HOMEWORK_TEXT_MAX)
    changed = conn.execute(
        "UPDATE homework SET due_date = ?, text = ?,"
        " task_id = CASE WHEN text = ? THEN task_id ELSE NULL END"
        " WHERE id = ? AND child_id = ?",
        (
            clean_date(due_date, field="Срок"),
            fresh,
            fresh,
            homework_id,
            child_id,
        ),
    )
    conn.commit()
    if changed.rowcount != 1:
        raise NotFound("Такого задания нет.")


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
    """Состояние задания. `cancelled` — учитель снял его, а не ребёнок сделал.

    Отменённое нельзя было выразить ничем, кроме «выполнено»: список оставался
    честным только ценой неправды о том, что ребёнок это сделал.
    """
    if status not in HOMEWORK_STATES:
        raise Invalid("Неизвестное состояние задания.")
    updated = conn.execute(
        "UPDATE homework SET status = ? WHERE id = ? AND child_id = ?",
        (status, homework_id, child_id),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого задания нет.")


def link_homework_to_task(
    conn: sqlite3.Connection, homework_id: int, child_id: int, task_id: int, *, commit: bool = True,
) -> None:
    """Разбор, открытый из домашки, остаётся связан с ней — для дашборда."""
    updated = conn.execute(
        "UPDATE homework SET task_id = ? WHERE id = ? AND child_id = ?",
        (task_id, homework_id, child_id),
    )
    if commit:
        conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого задания нет.")


def task_for_homework(conn: sqlite3.Connection, homework_id: int, child_id: int, moment: datetime) -> int:
    """Читает условие и связывает задачу одним изменением, до вызова модели."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT text, subject_id, task_id FROM homework WHERE id = ? AND child_id = ?",
            (homework_id, child_id),
        ).fetchone()
        if row is None:
            raise NotFound("Такого задания нет.")
        if row["task_id"] is not None:
            return int(row["task_id"])
        task_id = add_task(
            conn, child_id, row["text"], moment, subject_id=row["subject_id"],
            chapter_id=chapter_for_context(conn, row["subject_id"], None), commit=False,
        )
        link_homework_to_task(conn, homework_id, child_id, task_id, commit=False)
        return task_id


_CURRENT_CHAPTERS_FROM = (
    " FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
    " JOIN subject s ON s.id = b.subject_id"
    " WHERE b.kind = 'textbook' AND ch.is_current = 1"
    " AND b.outline_needs_review = 0 AND ch.outline_retired = 0"
)


def current_chapters(conn: sqlite3.Connection, subject_id: int) -> list[sqlite3.Row]:
    """Отмеченные текущими главы предмета — по одной на учебник.

    Только учебники: у тетради тоже отмечают место, где сейчас работают, но
    тема недели, тест по главе и мастерство живут в учебнике. Без этого
    фильтра тест «по одной главе» составлялся бы по странице упражнений, а
    `topic` и `mastery` ехали бы за ним.
    """
    return list(
        conn.execute(
            "SELECT ch.id, ch.title, ch.text, b.title AS book_title"
            + _CURRENT_CHAPTERS_FROM + " AND b.subject_id = ? ORDER BY ch.id",
            (subject_id,),
        )
    )


def current_chapters_by_subject(
    conn: sqlite3.Connection, child_id: int, year: int
) -> dict[int, list[sqlite3.Row]]:
    chapters: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT ch.id, ch.title, b.title AS book_title, b.subject_id"
        + _CURRENT_CHAPTERS_FROM + " AND s.child_id = ? AND s.year = ? ORDER BY ch.id",
        (child_id, year),
    ):
        chapters.setdefault(row["subject_id"], []).append(row)
    return chapters


def make_quiz(
    conn: sqlite3.Connection,
    child_id: int,
    subject_id: int,
    moment: datetime,
    *,
    chapter_id: int | None = None,
    pick_current: bool = True,
    count: int = 5,
    topic_id: int | None = None,
    preparation_mark_id: int | None = None,
) -> int:
    """Тест по ОДНОЙ главе, а не по строке из склеенных названий.

    Глава берётся отмеченная текущей или названная явно — так повторяется и
    просроченная тема, а не только то, что проходят на этой неделе.

    Две вещи, которых здесь не было и из-за которых тест «по главе» ею не был.
    Первое: в запрос уходили только НАЗВАНИЯ глав, а содержание учебника — нет,
    поэтому вопросы составлялись по знанию модели о теме вообще. Второе: при
    двух книгах названия склеивались в одну строку, а всем вопросам
    приписывалась `chapters[0]` — ответы по второй главе двигали мастерство
    первой, и «Где буксует» показывала не ту тему.
    """
    subject = own_subject(conn, child_id, subject_id)
    if preparation_mark_id is not None:
        from app.tutor.preparation import preparable_chapter

        preparable_chapter(conn, child_id, preparation_mark_id, chapter_id, subject_id=subject_id)
    chapters = current_chapters(conn, subject_id)
    if chapter_id is not None:
        chosen = conn.execute(
            "SELECT ch.id, ch.title, ch.text FROM chapter ch"
            " JOIN textbook b ON b.id = ch.textbook_id"
            " WHERE ch.id = ? AND b.subject_id = ? AND b.kind = 'textbook'"
            " AND b.outline_needs_review = 0 AND ch.outline_retired = 0",
            (chapter_id, subject_id),
        ).fetchone()
        if chosen is None:
            raise NotFound("Такой главы нет.")
    elif not pick_current:
        # Повторение темы, у которой главы нет вовсе («Общие задачи»):
        # спрашивать по предмету — единственное, что здесь осмысленно.
        chosen = None
    elif len(chapters) > 1:
        raise Invalid(
            "У этого предмета отмечено несколько текущих глав — выберите, по"
            " какой из них составить тест."
        )
    else:
        chosen = chapters[0] if chapters else None

    grade = conn.execute("SELECT grade FROM child WHERE id = ?", (child_id,)).fetchone()["grade"]
    topic = chosen["title"] if chosen is not None else subject["name"]
    prompt = (
        f"Составь {count} коротких вопросов для проверки понимания по теме «{topic}»"
        f" для ученика {grade} класса, предмет «{subject['name']}».\n"
        "Вопросы должны требовать одного короткого ответа — числа или слова.\n"
        'Ответь ТОЛЬКО массивом JSON вида [{"statement": "...", "answer": "..."}].'
    )
    # Куски берутся по ВСЕЙ главе, а не её началом. Прежде в запрос уходили
    # первые 3000 знаков, и повторные тесты по одной теме проверяли
    # преимущественно введение: вторая половина главы не спрашивалась никогда.
    material = excerpt.spread(
        (chosen["text"] or "").strip() if chosen is not None else "",
        limit=CHAPTER_EXCERPT_MAX,
    )
    if material:
        prompt += (
            "\n\nСпрашивай по этому тексту главы учебника, а не по теме вообще."
            " Распредели вопросы по разным его частям:\n"
            f"{material}"
        )
    try:
        reply = ask(conn, "quiz", [{"role": "user", "content": prompt}], max_tokens=900)
    except LLMUnavailable as error:
        raise Invalid("Помощник сейчас не отвечает — тест не составлен.") from error

    items = _parse_items(reply.text, max_statement=HOMEWORK_TEXT_MAX, max_answer=TITLE_MAX)[:count]
    if not items:
        raise Invalid("Не получилось составить тест. Попробуйте ещё раз.")

    # Тема вопросов — та самая глава, по тексту которой они составлены: иначе
    # результат теста некуда записать, и «Где буксует» оставалась пустой.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        selected_chapter = chosen["id"] if chosen is not None else None
        if preparation_mark_id is not None:
            preparable_chapter(conn, child_id, preparation_mark_id, chapter_id, subject_id=subject_id)
        if topic_id is None:
            topic_id = _ensure_topic(conn, subject_id, selected_chapter)
        else:
            selected = topic_of(conn, child_id, topic_id)
            if selected["subject_id"] != subject_id or selected["chapter_id"] != selected_chapter:
                raise Invalid("Тема изменилась. Открой список повторения заново.")
        quiz_id = conn.execute(
            "INSERT INTO quiz (child_id, subject_id, chapter_id, created_at)"
            " VALUES (?, ?, ?, ?)",
            (
                child_id,
                subject_id,
                selected_chapter,
                moment.isoformat(),
            ),
        ).lastrowid
        for item in items:
            conn.execute(
                "INSERT INTO quiz_item (quiz_id, topic_id, statement, answer)"
                " VALUES (?, ?, ?, ?)",
                (quiz_id, topic_id, item["statement"], item["answer"]),
            )
    return int(quiz_id)


def quiz_items(conn: sqlite3.Connection, quiz_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT * FROM quiz_item WHERE quiz_id = ? ORDER BY id", (quiz_id,))
    )


_UNCHECKABLE_QUIZ_ITEM = "Этот вопрос можно разобрать с помощником или пропустить без штрафа."


def answer_quiz_item(
    conn: sqlite3.Connection, item_id: int, child_id: int, given: str, today: date
) -> bool:
    """Ответ на вопрос теста. Записывается один раз, мастерство — тоже один раз.

    Форма исчезает после ответа, но POST к тому же вопросу сервер принимал
    сколько угодно раз и каждый раз двигал мастерство: четыре одинаковых
    верных ответа давали серию 4 и откладывали повторение на месяц. Хуже
    другое — после ошибки экран показывает эталон, и его можно было отправить
    ещё раз, заменив неверный результат верным. Повтор запроса после сетевого
    сбоя делал то же самое молча.

    Поэтому результат фиксируется условным `UPDATE`: меняется только
    неотвеченный вопрос, а повтор возвращает прежний результат без начисления.
    Ответ и мастерство — одной транзакцией: прежде ответ коммитился раньше, и
    при сбое в мастерстве повтор уходил в ранний выход ниже — тема не получала
    эту попытку уже никогда.
    """
    item = conn.execute(
        "SELECT qi.*, q.child_id FROM quiz_item qi JOIN quiz q ON q.id = qi.quiz_id"
        " WHERE qi.id = ?",
        (item_id,),
    ).fetchone()
    if item is None or item["child_id"] != child_id:
        raise NotFound("Такого вопроса нет.")
    if item["correct"] is not None:
        return bool(item["correct"])
    if item["answered_at"] is not None or not can_check(item["answer"]):
        raise Invalid(_UNCHECKABLE_QUIZ_ITEM)

    given = clean_multiline_text(given, field="Ответ", max_length=TITLE_MAX)
    correct = numbers.same_answer(given, item["answer"])
    if correct is None:
        raise Invalid(UNREADABLE)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        recorded = conn.execute(
            "UPDATE quiz_item SET given = ?, correct = ?, answered_at = ?"
            " WHERE id = ? AND answered_at IS NULL AND correct IS NULL",
            (given, int(correct), today.isoformat(), item_id),
        )
        if recorded.rowcount == 1:
            if item["topic_id"] is not None:
                record_mastery(conn, child_id, item["topic_id"], correct=correct, today=today)
            return correct

        # Между чтением и записью вопрос могли уже оценить или пропустить.
        saved = conn.execute("SELECT correct FROM quiz_item WHERE id = ?", (item_id,)).fetchone()
        if saved is None:
            raise NotFound("Такого вопроса нет.")
        if saved["correct"] is None:
            raise Invalid(_UNCHECKABLE_QUIZ_ITEM)
        return bool(saved["correct"])


def skip_uncheckable_item(
    conn: sqlite3.Connection, quiz_id: int, item_id: int, child_id: int, today: date,
) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        item = conn.execute(
            "SELECT qi.answer, qi.answered_at, qi.correct FROM quiz_item qi JOIN quiz q ON q.id = qi.quiz_id"
            " WHERE qi.id = ? AND q.id = ? AND q.child_id = ?",
            (item_id, quiz_id, child_id),
        ).fetchone()
        if item is None:
            raise NotFound("Такого вопроса нет.")
        if not item["answered_at"] and item["correct"] is None:
            if can_check(item["answer"]):
                raise Invalid("На этот вопрос можно ответить.")
            conn.execute("UPDATE quiz_item SET answered_at = ? WHERE id = ?", (today.isoformat(), item_id))


def task_for_quiz_item(
    conn: sqlite3.Connection, item_id: int, child_id: int, moment: datetime
) -> int:
    """Задача для разбора ошибочного вопроса теста. Повтор открывает ту же.

    Итог теста при этом не меняется: `quiz_item` уже зафиксирован, разбор идёт
    отдельной задачей. Прежде экран после ошибки показывал эталон и на этом
    заканчивался — понять, ПОЧЕМУ сходится именно так, было негде.

    Эталон брать у модели не надо: верный ответ вопроса уже известен.

    Ссылка записывается условно — только на пустое место, как и ответ в
    `answer_quiz_item`. Два одновременных нажатия оба видели пустую ссылку и
    оба заводили задачу, а второй `UPDATE` затирал первый: на вопрос
    приходилось две задачи, и одна из них не была видна нигде. Опоздавший
    запрос свою задачу убирает и открывает ту, что успела первой.
    """
    from app.tutor.store import add_task

    item = conn.execute(
        "SELECT qi.*, q.child_id, q.subject_id, q.chapter_id"
        " FROM quiz_item qi JOIN quiz q ON q.id = qi.quiz_id WHERE qi.id = ?",
        (item_id,),
    ).fetchone()
    if item is None or item["child_id"] != child_id:
        raise NotFound("Такого вопроса нет.")
    if item["discussion_task_id"] is not None:
        return int(item["discussion_task_id"])

    task_id = add_task(
        conn,
        child_id,
        item["statement"],
        moment,
        subject_id=item["subject_id"],
        chapter_id=item["chapter_id"],
        answer=item["answer"] if can_check(item["answer"]) else None,
    )
    with conn:
        linked = conn.execute(
            "UPDATE quiz_item SET discussion_task_id = ?"
            " WHERE id = ? AND discussion_task_id IS NULL",
            (task_id, item_id),
        )
        if linked.rowcount == 1:
            return task_id
        conn.execute("DELETE FROM task WHERE id = ?", (task_id,))
    return int(
        conn.execute(
            "SELECT discussion_task_id FROM quiz_item WHERE id = ?", (item_id,)
        ).fetchone()["discussion_task_id"]
    )


def list_quizzes(
    conn: sqlite3.Connection, child_id: int, *, limit: int = 5, offset: int = 0
) -> list[sqlite3.Row]:
    """Тесты ребёнка от свежих к старым, с результатом каждого.

    `offset` — чтобы за короткий список на экране заданий можно было
    заглянуть. Прежде запрос стоял прямо в экране и обрывался на пяти: шестой
    тест исчезал из интерфейса совсем, и вернуться к нему можно было, только
    угадав номер в адресе.
    """
    return list(
        conn.execute(
            "SELECT q.*, s.name AS subject_name,"
            " (SELECT COUNT(*) FROM quiz_item WHERE quiz_id = q.id) AS total,"
            " (SELECT COALESCE(SUM(correct), 0) FROM quiz_item WHERE quiz_id = q.id) AS right_ones,"
            " (SELECT COUNT(*) FROM quiz_item WHERE quiz_id = q.id"
            "  AND (answered_at IS NOT NULL OR correct IS NOT NULL)) AS answered,"
            " (SELECT COUNT(*) FROM quiz_item WHERE quiz_id = q.id AND correct IS NOT NULL) AS graded"
            " FROM quiz q LEFT JOIN subject s ON s.id = q.subject_id"
            " WHERE q.child_id = ? ORDER BY q.id DESC LIMIT ? OFFSET ?",
            (child_id, limit, offset),
        )
    )


def count_quizzes(conn: sqlite3.Connection, child_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM quiz WHERE child_id = ?", (child_id,)
    ).fetchone()[0]


def quiz_score(conn: sqlite3.Connection, quiz_id: int) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(correct), 0) AS right_ones"
        " FROM quiz_item WHERE quiz_id = ?",
        (quiz_id,),
    ).fetchone()
    return int(row["right_ones"]), int(row["total"])
