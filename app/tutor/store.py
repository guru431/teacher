"""Разбор задачи: задачи, сессии, реплики, похожие задания, мастерство.

Календарь и модель приходят снаружи (`moment`, `conn`): здесь только правила
хранения, чтобы разбор можно было проверить тестом без обращения к Ollama.
"""

import json
import logging
import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from time import monotonic

from app.clock import local_date, now
from app.errors import Conflict, Invalid, NotFound
from app.llm import LLMUnavailable, ask, budget_status
from app.tutor import dialog, excerpt, guard, numbers
from app.validation import PLACE_MAX, clean_multiline_text, clean_optional_text

log = logging.getLogger("teacher.tutor")

TASK_TEXT_MAX = 2000
ANSWER_MAX = 200
# Реплика ребёнка помощнику. В HTML стоит `maxlength`, но форму отправляет кто
# угодно и чем угодно: без серверного предела размер реплики ограничивал только
# лимит HTTP-тела, то есть мегабайты — и они уезжали в контекст модели.
NOTE_TO_HELPER_MAX = 1000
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
    status: str = "ready",
    book_id: int | None = None,
    place: str | None = None,
    commit: bool = True,
) -> int:
    """Завести задачу. `status='draft'` — условие ещё не подтверждено ребёнком.

    Предмет и глава проверяются на принадлежность здесь, а не только в роуте:
    внешние ключи подтверждают существование записи, но не то, что она этого
    ребёнка. Подставленный в форму `subject_id` второго ребёнка давал 303 и
    передавал модели текст ЕГО текущей главы — изоляция контуров обходилась
    через связанную запись, а не через адрес.
    """
    own_subject(conn, child_id, subject_id)
    own_chapter(conn, subject_id, chapter_id)
    own_book(conn, child_id, book_id)
    cursor = conn.execute(
        "INSERT INTO task (child_id, subject_id, chapter_id, source, text, image_path,"
        " answer, status, book_id, place, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            child_id,
            subject_id,
            chapter_id,
            source,
            clean_multiline_text(text, field="Задача", max_length=TASK_TEXT_MAX),
            image_path,
            (answer or "").strip()[:ANSWER_MAX] or None,
            status,
            book_id,
            clean_optional_text(place, field="Где задание", max_length=PLACE_MAX),
            moment.isoformat(),
        ),
    )
    if commit:
        conn.commit()
    return int(cursor.lastrowid)


def own_subject(
    conn: sqlite3.Connection, child_id: int, subject_id: int | None
) -> sqlite3.Row | None:
    """Предмет этого ребёнка. Чужой — 404, как и чужая карточка.

    404, а не 403: существование чужого предмета подтверждать незачем — по нему
    видно и состав класса, и то, что у второго ребёнка вообще есть записи.
    """
    if subject_id is None:
        return None
    row = conn.execute(
        "SELECT * FROM subject WHERE id = ? AND child_id = ?", (subject_id, child_id)
    ).fetchone()
    if row is None:
        raise NotFound("Такого предмета нет.")
    return row


def own_chapter(
    conn: sqlite3.Connection, subject_id: int | None, chapter_id: int | None
) -> sqlite3.Row | None:
    """Глава из книги этого предмета. Чужая — 404.

    Цепочка та же, что у предмета: `chapter → textbook → subject`. Без неё
    задача с чужой главой отдавала бы её текст в контекст модели.
    """
    if chapter_id is None:
        return None
    row = conn.execute(
        "SELECT ch.* FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
        " WHERE ch.id = ? AND b.subject_id IS ?",
        (chapter_id, subject_id),
    ).fetchone()
    if row is None:
        raise NotFound("Такой главы нет.")
    return row


def own_book(
    conn: sqlite3.Connection, child_id: int, book_id: int | None
) -> sqlite3.Row | None:
    """Книга этого ребёнка. Чужая — 404, как и чужой предмет.

    Цепочка `textbook → subject → child`. Без неё подставленный в форму чужой
    `book_id` утащил бы в контекст модели страницу чужой книги — и проверять
    его надо ДО чтения файлов и до первого вызова модели.
    """
    if book_id is None:
        return None
    row = conn.execute(
        "SELECT b.* FROM textbook b JOIN subject s ON s.id = b.subject_id"
        " WHERE b.id = ? AND s.child_id = ?",
        (book_id, child_id),
    ).fetchone()
    if row is None:
        raise NotFound("Такой книги нет.")
    return row


def chapter_for_context(
    conn: sqlite3.Connection,
    subject_id: int | None,
    book: sqlite3.Row | None,
    *,
    chapter_id: int | None = None,
) -> int | None:
    """Текущая глава, из которой брать правило. `None` — брать неоткуда.

    Одна функция на все входы разбора: и на новую задачу, и на домашку. Прежде
    каждый вход собирал контекст сам, и они разошлись — у домашки в запросе не
    было фильтра `kind = 'textbook'`, и правилом для неё могла стать страница
    упражнений из тетради.

    `chapter_id` — глава, ОТКРЫТАЯ ребёнком, и она сильнее отметки «текущая».
    Переход «читаю главу → спрашиваю» переносил только книгу и строку места, а
    глава выбиралась заново по школьной отметке: вопрос из пройденной главы
    приписывался текущей — ей же начислялись результаты, а помощник получал
    правило другой темы. Из тетради такая глава не берётся: тема недели, тест
    и мастерство живут в учебнике, а место из тетради и так уходит в контекст
    отдельным куском.

    Правило написано в УЧЕБНИКЕ, поэтому ищется только среди них. Если ребёнок
    указал сам учебник, берётся отмеченная в нём глава: это точнее любой
    догадки по предмету. Иначе — единственная отмеченная в предмете; при
    нескольких не берётся никакая. Произвольная первая — это чужая тема в
    контексте модели, а не «лучше, чем ничего».
    """
    if chapter_id is not None:
        chosen = own_chapter(conn, subject_id, chapter_id)
        if book is not None and chosen["textbook_id"] != book["id"]:
            raise Invalid("Эта глава относится к другой книге. Выбери книгу заново.")
        kind = conn.execute(
            "SELECT kind, outline_needs_review FROM textbook WHERE id = ?", (chosen["textbook_id"],)
        ).fetchone()
        if (kind is not None and kind["kind"] == "textbook"
                and not kind["outline_needs_review"] and not chosen["outline_retired"]):
            return int(chosen["id"])
    if book is not None and book["kind"] == "textbook" and not book["outline_needs_review"]:
        own = conn.execute(
            "SELECT id FROM chapter WHERE textbook_id = ? AND is_current = 1 AND outline_retired = 0",
            (book["id"],),
        ).fetchone()
        if own is not None:
            return int(own["id"])
    if subject_id is None:
        return None
    marked = list(
        conn.execute(
            "SELECT ch.id FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
            " WHERE ch.is_current = 1 AND ch.outline_retired = 0 AND b.subject_id = ? AND b.kind = 'textbook'"
            " AND b.outline_needs_review = 0"
            " ORDER BY ch.id",
            (subject_id,),
        )
    )
    return int(marked[0]["id"]) if len(marked) == 1 else None


def agreeing_subject(
    conn: sqlite3.Connection, child_id: int, subject_id: int | None, book_id: int | None
) -> tuple[int | None, sqlite3.Row | None]:
    """Свести предмет и книгу в один контекст. Противоречие — отказ.

    Оба списка формы независимы, а сервер проверял только принадлежность
    ребёнку: задача по математике с тетрадью по русскому принималась, и в
    контекст модели уезжало место из книги другого предмета. Книга при этом
    сама знает свой предмет, поэтому выбранная без предмета его и задаёт —
    прежде в таком случае правило не подставлялось вовсе.
    """
    own_subject(conn, child_id, subject_id)
    book = own_book(conn, child_id, book_id)
    if book is None:
        return subject_id, None
    if subject_id is None:
        return int(book["subject_id"]), book
    if int(book["subject_id"]) != subject_id:
        raise Invalid(
            "Эта книга относится к другому предмету. Выбери ту, из которой"
            " задание, — или смени предмет."
        )
    return subject_id, book


# «с. 14», «стр. 14», «страница 14». Номер берётся только тогда, когда он
# назван однозначно: «упражнение 5» — это номер задания, а не страницы, и
# подставлять по нему чужую страницу хуже, чем не подставлять ничего.
_PAGE_IN_PLACE = re.compile(r"\b(?:с|стр|страница)\.?\s*(\d{1,4})\b", re.IGNORECASE)


def page_text_for(
    conn: sqlite3.Connection, book_id: int | None, place: str | None
) -> str | None:
    """Текст страницы, названной в пометке задачи. `None` — подставлять нечего.

    Ребёнок называет ПЕЧАТНУЮ страницу — ту, что напечатана в углу листа, — а
    `book_page.number` считает листы файла, начиная с обложки. У сканов это
    разные числа: два титульных листа сдвигают всю книгу на два, и «с. 14»
    отдавала помощнику соседнюю страницу с чужими упражнениями. Разницу хранит
    `textbook.page_offset`, её задаёт родитель, проверив по двум страницам;
    ноль — нумерация файла и книги совпадают.
    """
    if not book_id or not place:
        return None
    found = _PAGE_IN_PLACE.search(place)
    if not found:
        return None
    row = conn.execute(
        "SELECT p.text FROM book_page p JOIN textbook b ON b.id = p.textbook_id"
        " WHERE p.textbook_id = ? AND p.number = ? + b.page_offset"
        " AND b.outline_needs_review = 0"
        " AND (b.page_offset = 0 OR b.page_offset_for IS NULL OR b.page_offset_for = b.file_path)",
        (book_id, int(found.group(1))),
    ).fetchone()
    return (row["text"] or None) if row else None


SOLVE = (
    "Реши школьную задачу и верни ТОЛЬКО итоговый ответ — число или короткую"
    " фразу, без хода решения, без пояснений и без единиц, если их нет в"
    " вопросе. Если задача не решается однозначно, ответь одним словом:"
    " неизвестно.\n\nЗадача: "
)
# Что модель отвечает, когда решить не смогла. Такой «ответ» хуже отсутствия:
# сверка объявила бы неверным любое решение ребёнка.
_NOT_SOLVED = ("неизвестно", "не знаю", "нет ответа", "unknown")


def solve_statement(
    conn: sqlite3.Connection, statement: str, *, timeout: float | None = None,
) -> str | None:
    """Эталонный ответ к тексту задания. `None` — решить не удалось.

    Отдельно от `solve`, потому что решать приходится и задание из тетради, у
    которого своей строки в `task` нет вовсе.
    """
    try:
        return _solve_statement(conn, statement, timeout=timeout)
    except LLMUnavailable:
        log.info("solver: эталон не получен, разбор идёт без сверки")
        return None


def _solve_statement(
    conn: sqlite3.Connection, statement: str, *, timeout: float | None = None,
) -> str | None:
    reply = ask(
        conn,
        "solver",
        [{"role": "user", "content": SOLVE + statement}],
        temperature=0.0,
        max_tokens=120,
        timeout=timeout,
    )

    answer = " ".join(reply.text.split())[:ANSWER_MAX]
    if not answer or answer.casefold().rstrip(".!") in _NOT_SOLVED:
        return None
    return answer


SOLVE_LEASE = timedelta(minutes=2)
SOLVE_PAUSE = timedelta(minutes=5)
SOLVE_ATTEMPTS_MAX = 3


def reference_retry_ready(task: sqlite3.Row, moment: datetime) -> bool:
    """Ту же готовность используют кнопка, POST и захват попытки."""
    return (
        task["solve_state"] != "unknown"
        and (not task["solve_at"] or datetime.fromisoformat(task["solve_at"]) + SOLVE_LEASE <= moment)
        and (not task["solve_retry_after"] or datetime.fromisoformat(task["solve_retry_after"]) <= moment)
    )


def solve(conn: sqlite3.Connection, task_id: int, moment: datetime | None = None) -> str | None:
    """Убедиться, что у задачи есть эталон. Возвращает его или None.

    Отдельный вызов отдельной ролью, а не часть диалога: эталон нужен, чтобы
    сверять ответ ребёнка и чтобы стражу было с чем сравнивать реплику, — и он
    не попадает в контекст разбора вовсе. Это главная мера, а страж дополнительно
    блокирует совпадение с эталоном, если модель сама вычислит результат.

    Происхождение эталона — часть контракта, и solver тут не единственный
    источник. У вопроса теста верный ответ известен заранее
    (`quiz_item.answer`), у похожего задания его придумала модель вместе с
    условием. Готовый эталон НЕ пересчитывается: прежде инициализация звала
    solver безусловно, и у вопроса «2+2» записанный эталон 4 заменялся тем, что
    ответил solver, — ребёнок получал разные проверки одного и того же вопроса.

    Модель может не ответить (Ollama лежит, лимит исчерпан) или честно сказать
    «неизвестно» — тогда эталона нет, и это не ошибка: разбор идёт как прежде,
    а «Проверить» отвечает, что сверять нечем.
    """
    moment = moment or now()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        task = conn.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            raise NotFound("Такой задачи нет.")
        if task["answer"] or not reference_retry_ready(task, moment):
            return task["answer"]
        attempts = 1 if task["solve_retry_after"] else task["solve_attempts"] + 1
        retry_after = (moment + SOLVE_PAUSE).isoformat() if attempts >= SOLVE_ATTEMPTS_MAX else None
        conn.execute(
            "UPDATE task SET solve_attempts = ?, solve_at = ?, solve_retry_after = ? WHERE id = ?",
            (attempts, moment.isoformat(), retry_after, task_id),
        )
    try:
        answer = _solve_statement(conn, task["text"])
        state = "done" if answer else "unknown"
    except LLMUnavailable:
        answer, state = None, "unavailable"
    # Веб-вызовы защищены `claim_new_session`, но запоздавший solver тоже не
    # должен подменять уже сохранённый эталон. Модель вызывается ДО транзакции.
    with conn:
        conn.execute(
            "UPDATE task SET answer = ?, solve_state = ?, solve_at = NULL, solve_retry_after = ?"
            " WHERE id = ? AND instance_key = ? AND solve_at = ? AND nullif(answer, '') IS NULL",
            (answer, state, retry_after if state == "unavailable" else None,
             task_id, task["instance_key"], moment.isoformat()),
        )
        saved = conn.execute(
            "SELECT answer FROM task WHERE id = ? AND instance_key = ?", (task_id, task["instance_key"]),
        ).fetchone()
    return saved["answer"] if saved else None


def start_session(
    conn: sqlite3.Connection, child_id: int, task_id: int, moment: datetime
) -> int:
    """Открыть разбор задачи. Один разбор на задачу: двойное нажатие — не два.

    Задача и разбор заводятся под одной блокировкой записи (`BEGIN IMMEDIATE`):
    проверка «разбора ещё нет» и вставка разошлись бы на двух одновременных
    запросах — двойное нажатие на медленной форме или повтор после таймаута
    давали два разбора одной задачи, каждый со своим вызовом модели.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        task = conn.execute(
            "SELECT child_id, status FROM task WHERE id = ?", (task_id,)
        ).fetchone()
        if task is None:
            raise NotFound("Такой задачи нет.")
        # Чужая задача — 404 снаружи: подтверждать её существование незачем.
        if task["child_id"] != child_id:
            raise NotFound("Такой задачи нет.")
        if task["status"] == "draft":
            raise Invalid("Условие этой задачи ещё не подтверждено.")

        started = conn.execute(
            "SELECT id FROM session WHERE task_id = ? ORDER BY id LIMIT 1", (task_id,)
        ).fetchone()
        if started is not None:
            return int(started["id"])
        cursor = conn.execute(
            "INSERT INTO session (child_id, task_id, stage, started_at)"
            " VALUES (?, ?, 1, ?)",
            (child_id, task_id, moment.isoformat()),
        )
    return int(cursor.lastrowid)


# Сколько ждём чужое наполнение разбора, прежде чем забрать его себе. Внутри
# заявки — solver и первая подсказка: два вызова модели подряд, каждый до
# полутора минут. Меньше — и медленная модель выглядела бы как упавший процесс;
# больше — и разбор без единой реплики стоял бы запертым дольше, чем нужно.
SETUP_LEASE = timedelta(minutes=5)


def claim_new_session(
    conn: sqlite3.Connection, session_id: int, moment: datetime
) -> bool:
    """Взять на себя первое наполнение разбора. `False` — его делает кто-то другой.

    `start_session` делает однократной ЗАПИСЬ разбора, но не всю операцию:
    два одновременных подтверждения одного черновика получали одну сессию и оба
    видели пустую историю — значит, оба звали solver и оба писали первую
    подсказку. Проверка «реплик ещё нет» для этого не годится в принципе:
    первая реплика появляется через полторы минуты после начала работы.

    Заявка ставится одним условным `UPDATE` под `BEGIN IMMEDIATE`, поэтому
    выигрывает ровно один запрос. Разбор, где реплики уже есть, не занимает
    никто — это и есть прежнее «сессия уже начата». Просроченную заявку
    (`SETUP_LEASE`) на пустом разборе можно забрать: иначе упавший посреди
    работы процесс запирал бы задачу навсегда.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            "UPDATE session SET setup_at = ?"
            " WHERE id = ? AND (setup_at IS NULL OR setup_at < ?)"
            " AND NOT EXISTS (SELECT 1 FROM message WHERE session_id = ?)",
            (
                moment.isoformat(),
                session_id,
                (moment - SETUP_LEASE).isoformat(),
                session_id,
            ),
        )
    return claimed.rowcount == 1


def release_new_session(conn: sqlite3.Connection, session_id: int) -> None:
    """Снять заявку, если наполнить разбор не удалось.

    Без этого отказ модели или ошибка базы оставляли бы разбор пустым и занятым
    до конца срока: ребёнок видел бы экран без единой реплики и без способа
    начать. Разбор, в котором реплики появились, не трогается — он начат.
    """
    conn.execute(
        "UPDATE session SET setup_at = NULL WHERE id = ?"
        " AND NOT EXISTS (SELECT 1 FROM message WHERE session_id = ?)",
        (session_id, session_id),
    )
    conn.commit()


def confirm_draft(
    conn: sqlite3.Connection, task_id: int, child_id: int, text: str, *, instance_key: str | None = None,
) -> bool:
    """Подтвердить распознанное условие: черновик становится задачей.

    Возвращает `False`, если задача уже не черновик, — значит, разбор начал
    кто-то другой (второе нажатие, повтор после таймаута формы). Переход
    атомарен: `UPDATE ... WHERE status = 'draft'` либо меняет строку, либо нет,
    и два одновременных подтверждения не превращаются в два разбора.
    """
    fresh = clean_multiline_text(text, field="Задача", max_length=TASK_TEXT_MAX)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        task = conn.execute(
            "SELECT child_id, instance_key FROM task WHERE id = ?", (task_id,)
        ).fetchone()
        if task is None or task["child_id"] != child_id:
            raise NotFound("Такой задачи нет.")
        if instance_key is not None and task["instance_key"] != instance_key:
            raise Conflict("Черновик изменился. Открой его заново.")
        changed = conn.execute(
            "UPDATE task SET text = ?, status = 'ready' WHERE id = ? AND status = 'draft'",
            (fresh, task_id),
        )
    return changed.rowcount == 1


def drafts_of(
    conn: sqlite3.Connection, child_id: int, limit: int = 5, *, offset: int = 0
) -> list[sqlite3.Row]:
    """Распознанные, но не подтверждённые условия. Работа модели не теряется.

    Закрытая после распознавания вкладка прежде оставляла задачу невидимой:
    история показывает только разборы, а разбора у черновика нет. Повторная
    загрузка того же снимка заставляла ждать распознавание заново.
    """
    return list(
        conn.execute(
            "SELECT * FROM task WHERE child_id = ? AND status = 'draft'"
            " ORDER BY id DESC LIMIT ? OFFSET ?",
            (child_id, limit, offset),
        )
    )


def count_drafts(conn: sqlite3.Connection, child_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM task WHERE child_id = ? AND status = 'draft'", (child_id,)
    ).fetchone()[0]


def session_of(conn: sqlite3.Connection, session_id: int, child_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT s.*, t.text AS task_text, t.answer AS task_answer, t.chapter_id,"
        " t.subject_id, t.book_id, t.place, t.instance_key, t.solve_state, t.solve_attempts, t.solve_at, t.solve_retry_after,"
        " b.title AS book_title, b.kind AS book_kind, c.grade AS grade"
        " FROM session s JOIN task t ON t.id = s.task_id"
        " LEFT JOIN textbook b ON b.id = t.book_id"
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


def _dialog_history(conn: sqlite3.Connection, session_id: int) -> list[tuple[str, str]]:
    past: list[tuple[str, str]] = []
    guesses = 0
    for row in history(conn, session_id):
        role, content = row["role"], row["content"]
        if role == "helper" and (
            row["guard_verdict"] != "clean"
            or (row["model"] is None and content in {NO_REFERENCE, UNREADABLE, RIGHT, WRONG, ENOUGH_GUESSING})
        ):
            continue
        if role == "system":
            continue
        if role == "child":
            if row["is_unchecked_answer"]:
                continue
            if row["is_answer"] or (row["is_answer"] is None and content.startswith("Мой ответ: ")):
                guesses += 1
                continue
        if guesses:
            past.append(("child", f"Ребёнок пробовал проверить ответ (попыток: {guesses})."))
            guesses = 0
        past.append((role, content))
    if guesses:
        past.append(("child", f"Ребёнок пробовал проверить ответ (попыток: {guesses})."))
    return past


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
    is_answer: bool = False,
    is_unchecked_answer: bool = False,
    guard_retried: bool = False,
    commit: bool = True,
) -> None:
    conn.execute(
        "INSERT INTO message (session_id, role, content, guard_verdict, stage, model,"
        " tokens, created_at, is_answer, is_unchecked_answer, guard_retried)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, role, content, verdict, stage, model, tokens, moment.isoformat(),
         is_answer, is_unchecked_answer, guard_retried),
    )
    if commit:
        conn.commit()


def hint(
    conn: sqlite3.Connection,
    session_id: int,
    child_id: int,
    moment: datetime,
    *,
    child_note: str | None = None,
    advance: bool = False,
    confused: bool = False,
) -> Turn:
    """Ход разбора: подсказка текущей (или следующей) ступени.

    `advance` — нажата «ещё подсказка»: ступень двигается явно, а не по
    догадке модели о том, что ребёнок понял.
    """
    if child_note:
        child_note = clean_multiline_text(
            child_note, field="Сообщение", max_length=NOTE_TO_HELPER_MAX
        )
    # Состояние, история и новая реплика образуют один снимок. Транзакция
    # заканчивается до обращения к модели; после него снимок проверяется снова.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        session = session_of(conn, session_id, child_id)
        if session["ended_at"]:
            raise Invalid("Этот разбор уже закончен.")
        stage = dialog.next_stage(session["stage"]) if advance else session["stage"]
        past = _dialog_history(conn, session_id)
        if confused:
            conn.execute("UPDATE session SET confusions = confusions + 1 WHERE id = ?", (session_id,))
        if child_note:
            _remember(conn, session_id, "child", child_note, moment, stage=session["stage"], commit=False)
        revision = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM message WHERE session_id = ?", (session_id,)
        ).fetchone()[0]

    chapter_text = None
    if session["chapter_id"]:
        chapter = conn.execute(
            "SELECT ch.text FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
            " WHERE ch.id = ? AND ch.outline_retired = 0 AND b.outline_needs_review = 0",
            (session["chapter_id"],),
        ).fetchone()
        # Из главы берётся то, что относится к вопросу, а не всегда её начало.
        # Глава распознанного учебника — десятки тысяч знаков, и правило из её
        # середины в контекст не попадало, даже если ребёнок спрашивал именно
        # о нём: срезались первые 4000 и на этом всё.
        chapter_text = excerpt.about(
            chapter["text"] if chapter else None,
            f"{session['task_text']} {session['place'] or ''} {child_note or ''}",
            limit=dialog.CHAPTER_TEXT_LIMIT,
        )

    # Тетрадь: сперва названная в пометке страница, иначе отмеченное в тетради
    # место. Чужая книга сюда не попадёт — `book_id` проверен `own_book` при
    # заведении задачи.
    workbook_text = page_text_for(conn, session["book_id"], session["place"])
    if workbook_text is None and session["book_id"]:
        current = conn.execute(
            "SELECT ch.text FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
            " WHERE b.id = ? AND b.kind = 'workbook' AND ch.is_current = 1"
            " AND b.outline_needs_review = 0 AND ch.outline_retired = 0",
            (session["book_id"],),
        ).fetchone()
        workbook_text = current["text"] if current else None
    if workbook_text and chapter_text and workbook_text in chapter_text:
        workbook_text = None

    if confused and child_note != CONFUSED_NOTE:
        child_note = f"{CONFUSED_NOTE}\n\n{child_note}" if child_note else CONFUSED_NOTE
    request = dialog.build(
        stage=stage,
        grade=session["grade"],
        task_text=session["task_text"],
        history=past,
        chapter_text=chapter_text,
        workbook_text=workbook_text,
        book_kind=session["book_kind"],
        child_note=child_note,
    )

    first_reply = None
    try:
        reply = ask(conn, "dialog", request.messages)
    except LLMUnavailable as error:
        # Ступень остаётся прежней: подсказки не было. Прежде «ещё подсказка»
        # при молчащей модели двигала её всё равно — ребёнок видел сообщение об
        # ошибке, следующее нажатие давало подсказку ступени через одну, а та, на
        # которую он нажал, не показывалась никогда. Лестницу проматывал сбой
        # сети, а не понимание.
        shown, verdict, reply = str(error), "error", None
    if (
        reply is not None
        and guard.leaks_answer(reply.text, session["task_answer"], stage=stage)
        and not budget_status(conn, local_date(now()))
    ):
        # Одна короткая попытка. Черновик с утёкшим ответом в контекст не входит.
        retry_messages = [
            {
                **request.messages[0],
                "content": request.messages[0]["content"] + (
                    "\n\nВместо выполнения ступени задай один наводящий вопрос. "
                    "Не вычисляй, не называй ответ и не используй нумерованный список."
                ),
            },
            *request.messages[1:],
        ]
        try:
            retry = ask(conn, "dialog", retry_messages, timeout=30, max_tokens=120)
        except LLMUnavailable:
            pass
        else:
            first_reply, reply = reply, retry

    # Эталон в контекст не попадал; здесь — второй замок на случай, если модель
    # угадала ответ сама. Ступень передаётся потому, что на ней держится одно
    # исключение: полный разбор примера на других числах разрешён только там,
    # где его заказывает лестница.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = session_of(conn, session_id, child_id)
        if current["instance_key"] != session["instance_key"]:
            return Turn(text="Разбор уже изменился. Открой последнюю реплику.", stage=current["stage"], verdict="stale")
        if reply is not None:
            shown, verdict = guard.screen(reply.text, current["task_answer"], stage=stage)
        if verdict != "clean":
            stage = session["stage"]
        saved = conn.execute(
            "UPDATE session SET stage = ? WHERE id = ? AND ended_at IS NULL AND stage = ?"
            " AND NOT EXISTS (SELECT 1 FROM message WHERE session_id = ? AND id > ?)",
            (stage, session_id, session["stage"], session_id, revision),
        )
        if saved.rowcount != 1:
            return Turn(text="Разбор уже изменился. Открой последнюю реплику.", stage=current["stage"], verdict="stale")
        _remember(
            conn, session_id, "helper", shown, moment, verdict=verdict, stage=stage,
            model=reply.model if reply else None,
            tokens=sum(item.tokens_in + item.tokens_out for item in (first_reply, reply) if item),
            guard_retried=first_reply is not None,
            commit=False,
        )
    return Turn(text=shown, stage=stage, verdict=verdict)


def finish(
    conn: sqlite3.Connection,
    session_id: int,
    child_id: int,
    outcome: str,
    moment: datetime,
    *,
    source: str = "self_report",
) -> None:
    """Закончить разбор. `source` — откуда взялся исход.

    Это не украшение отчёта. «Я решил сам» и ответ, сошедшийся с эталоном,
    писались одинаковым `outcome = 'solved'`, и разницы между «проверено» и
    «ребёнок сказал, что получилось» не оставалось нигде: обе записи одинаково
    шли в очки, в серию дней и в семейную цель, а родителю показывались как
    измеренный результат.
    """
    if outcome not in ("solved", "gave_up", "abandoned"):
        raise Invalid("Неизвестный исход разбора.")
    if source not in ("checked", "self_report", "parent"):
        raise Invalid("Неизвестный источник исхода.")
    session_of(conn, session_id, child_id)
    # Завершается только ОТКРЫТЫЙ разбор. Прежде `finish` переписывал любой, в
    # том числе давно законченный: повтор формы из старой вкладки заменял
    # проверенный `checked/solved` на `self_report/gave_up`, а повтор «решил
    # сам» переносил дату завершения на другую неделю — менялись статистика,
    # очки и семейная цель без единого нового учебного действия. Повтор теперь
    # ничего не делает и оставляет прежний результат; заново открыть разбор
    # может только взрослый (`reopen_with_parent`) — это отдельный переход.
    _close(conn, session_id, outcome, source, moment)
    conn.commit()


def _close(
    conn: sqlite3.Connection, session_id: int, outcome: str, source: str, moment: datetime
) -> bool:
    """Закрыть открытый разбор без коммита. `False` — он уже был закрыт."""
    closed = conn.execute(
        "UPDATE session SET ended_at = ?, outcome = ?, outcome_source = ?"
        " WHERE id = ? AND ended_at IS NULL",
        (moment.isoformat(), outcome, source, session_id),
    )
    return closed.rowcount == 1


def confirm_by_parent(
    conn: sqlite3.Connection, session_id: int, child_id: int, moment: datetime,
) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        session_of(conn, session_id, child_id)
        conn.execute(
            "UPDATE session SET ended_at = ?, outcome = 'solved', outcome_source = 'parent'"
            " WHERE id = ? AND (ended_at IS NULL OR outcome = 'gave_up')",
            (moment.isoformat(), session_id),
        )


def override_reference(
    conn: sqlite3.Connection, session_id: int, child_id: int, answer: str,
) -> None:
    answer = clean_multiline_text(answer, field="Эталон", max_length=ANSWER_MAX)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        session = session_of(conn, session_id, child_id)
        conn.execute(
            "UPDATE task SET answer = ?, solve_state = 'done', solve_at = NULL,"
            " solve_retry_after = NULL, solve_attempts = 0 WHERE id = ?",
            (answer, session["task_id"]),
        )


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
    "Мы перебрали уже много вариантов, и сверять я их больше не буду. Расскажи"
    " своими словами, как ты считал, в поле «Напиши сюда»,"
    " и разберём место, где сбилось. После твоего рассказа проверка снова откроется."
)


def reopen_with_parent(
    conn: sqlite3.Connection, session_id: int, child_id: int, note: str, moment: datetime
) -> None:
    """Взрослый пишет в разбор, сохраняя уже подтверждённое решение.

    «Застрял» становится приостановкой, а не концом: ребёнок возвращается к
    тому же разбору со всей историей, а реплика родителя стоит в ней наравне с
    подсказками помощника — видно, где объяснил человек, а где модель.
    """
    content = clean_multiline_text(note, field="Сообщение", max_length=NOTE_TO_HELPER_MAX)
    # `parent_reply_at` без `parent_reply_seen_at` — это «ответ есть, ребёнок
    # его ещё не видел». Иначе ответ, написанный после того как ребёнок закрыл
    # вкладку, обнаруживался только случайным открытием истории.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        session = session_of(conn, session_id, child_id)
        _remember(conn, session_id, "parent", content, moment, commit=False)
        if session["outcome"] == "solved" and session["outcome_source"] in {"checked", "parent"}:
            conn.execute(
                "UPDATE session SET parent_reply_at = ?, parent_reply_seen_at = NULL WHERE id = ?",
                (moment.isoformat(), session_id),
            )
            return
        conn.execute(
            "UPDATE session SET ended_at = NULL, outcome = NULL, outcome_source = NULL,"
            " parent_reply_at = ?, parent_reply_seen_at = NULL WHERE id = ?",
            (moment.isoformat(), session_id),
        )


def mark_parent_reply_seen(conn: sqlite3.Connection, session_id: int) -> None:
    """Ребёнок открыл разбор после ответа взрослого — метка «новое» гаснет."""
    conn.execute(
        "UPDATE session SET parent_reply_seen_at = parent_reply_at"
        " WHERE id = ? AND parent_reply_at IS NOT NULL",
        (session_id,),
    )
    conn.commit()


def unread_parent_replies(conn: sqlite3.Connection, child_id: int) -> list[sqlite3.Row]:
    """Разборы, где взрослый ответил, а ребёнок ещё не заходил."""
    return list(
        conn.execute(
            "SELECT s.id, s.parent_reply_at, t.text AS task_text"
            " FROM session s JOIN task t ON t.id = s.task_id"
            " WHERE s.child_id = ? AND s.parent_reply_at IS NOT NULL"
            " AND (s.parent_reply_seen_at IS NULL"
            "      OR s.parent_reply_seen_at < s.parent_reply_at)"
            " ORDER BY s.id DESC",
            (child_id,),
        )
    )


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
    given = clean_multiline_text(given, field="Ответ", max_length=ANSWER_MAX)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        session = session_of(conn, session_id, child_id)
        if session["ended_at"]:
            raise Invalid("Этот разбор уже закончен.")
        expected, stage = session["task_answer"], session["stage"]
        attempts = _guesses_since_explaining(conn, session_id)
        correct = None
        if attempts >= ANSWER_ATTEMPTS_MAX:
            feedback = ENOUGH_GUESSING
        elif not can_check(expected):
            feedback = NO_REFERENCE
        else:
            correct = numbers.same_answer(given, expected)
            if correct is None:
                feedback = UNREADABLE
            elif correct:
                feedback = RIGHT
                _close(conn, session_id, "solved", "checked", moment)
            else:
                feedback = WRONG if attempts + 1 < ANSWER_ATTEMPTS_MAX else ENOUGH_GUESSING

        _remember(
            conn, session_id, "child", f"Мой ответ: {given}", moment,
            stage=stage,
            is_answer=correct is not None or attempts >= ANSWER_ATTEMPTS_MAX,
            is_unchecked_answer=feedback in {NO_REFERENCE, UNREADABLE},
            commit=False,
        )
        _remember(conn, session_id, "helper", feedback, moment, stage=stage, commit=False)
        if correct is not None:
            topic_id = _ensure_topic(conn, session["subject_id"], session["chapter_id"])
            if topic_id is not None:
                record_mastery(conn, child_id, topic_id, correct=correct, today=local_date(moment))
    return correct


def _guesses_since_explaining(conn: sqlite3.Connection, session_id: int) -> int:
    """Сколько ответов подряд ребёнок прислал, ничего не объяснив.

    Счёт идёт от последней содержательной реплики — своей («я делил столбиком»)
    или взрослого. Это и есть путь продолжения после исчерпанного бюджета:
    перебор останавливается, а рассказ о ходе решения открывает проверку
    заново. Без такого сброса единственным выходом из разбора оставалась бы
    кнопка «я застрял».

    Рассказом считается не любая реплика: «.» через «сказать помощнику»
    сбрасывала счёт, и перебор шёл дальше без единого слова о решении. Теперь
    нужна хоть короткая фраза (`_explains`), а повтор уже сказанного в этом
    разборе не считается. Смысла это не проверяет — его видит взрослый в
    истории; граница лишь не даёт обойти себя одним символом.
    """
    guesses = 0
    told: set[str] = set()
    for row in conn.execute(
        "SELECT role, content, is_answer, is_unchecked_answer FROM message WHERE session_id = ?"
        " AND role IN ('child', 'parent') ORDER BY id",
        (session_id,),
    ):
        if row["role"] == "parent":
            guesses = 0
        elif row["is_answer"] or (
            row["is_answer"] is None and row["content"].startswith("Мой ответ: ")
        ):
            guesses += 1
        elif not row["is_unchecked_answer"]:
            said = " ".join(row["content"].casefold().split())
            if said != CONFUSED_NOTE.casefold() and said not in told and _explains(said):
                guesses = 0
            told.add(said)
    return guesses


# Сколько надо написать, чтобы реплика считалась рассказом о ходе решения.
# «Я сложил 7 и 8» проходит, «.», «ок» и «не знаю» — нет.
EXPLANATION_MIN_WORDS = 3
EXPLANATION_MIN_LETTERS = 8
CONFUSED_NOTE = "Мне непонятно. Объясни, пожалуйста, по-другому и проще."


def _explains(note: str) -> bool:
    words = re.findall(r"\w+", note)
    letters = sum(char.isalpha() for char in note)
    return len(words) >= EXPLANATION_MIN_WORDS and letters >= EXPLANATION_MIN_LETTERS


# Номер упражнения в начале строки: «Упражнение 6.», «6.», «№ 6». Строки без
# номера — подписи к рисункам и указания вроде «Реши устно».
_EXERCISE = re.compile(
    r"^\s*(?:упражнение\s*|№\s*)?(\d{1,3})[.)]\s+\S", re.IGNORECASE | re.MULTILINE
)


def exercises_near(text: str, after: str | None, *, count: int = 3) -> list[str]:
    """Упражнения со страницы тетради, идущие после разобранного.

    Берутся соседние, а не любые: ребёнок разобрал № 5, и закреплять ему № 6-8
    с той же страницы, а не случайные из книги.
    """
    starts = [(match.start(), match.group(1)) for match in _EXERCISE.finditer(text)]
    if not starts:
        return []
    bounds = [start for start, _ in starts] + [len(text)]
    pieces = [text[bounds[i] : bounds[i + 1]].strip() for i in range(len(starts))]
    numbers_found = [number for _, number in starts]
    begin = numbers_found.index(after) + 1 if after in numbers_found else 0
    return [piece for piece in pieces[begin : begin + count] if piece]


PRACTICE_TARGET = 3
# Несколько запросов за один POST, с запасом до таймаута Apache.
PRACTICE_SECONDS = 240


def make_practice(
    conn: sqlite3.Connection, task_id: int, moment: datetime, *, count: int = PRACTICE_TARGET, fill: bool = False,
) -> list[sqlite3.Row]:
    """Похожие задания: те же правила, другие числа.

    Просим модель вернуть JSON — свободный текст пришлось бы разбирать
    регулярками, а он у каждой модели свой. Ответы здесь хранятся: они нужны
    для проверки и ребёнку не показываются.

    Исключение — задача из распознанной тетради: тогда задания не выдумываются,
    а берутся со страницы, соседние с разобранным.
    """
    task = conn.execute(
        "SELECT text, book_id, place, instance_key FROM task WHERE id = ?", (task_id,)
    ).fetchone()
    if task is None:
        raise NotFound("Такой задачи нет.")

    existing = _practice_of(conn, task_id)
    if len(existing) >= count or (existing and not fill):
        return existing
    missing = count - len(existing)
    seen = {row["statement"].casefold() for row in existing}
    pending: list[tuple[str, str, int]] = []
    deadline = monotonic() + PRACTICE_SECONDS

    # Тетрадь распознана — задания берём из неё, а не выдумываем. Эталон к
    # каждому добывает solver. Если часть подходящих заданий не удалось
    # проверить, недостающие добираются генерацией.
    page = page_text_for(conn, task["book_id"], task["place"])
    if page:
        number = _PAGE_IN_PLACE.sub("", task["place"] or "")
        found = re.search(r"№\s*(\d{1,3})", number)
        picked = exercises_near(page, found.group(1) if found else None, count=count)
        for level, statement in enumerate(picked, start=1):
            statement = statement[:TASK_TEXT_MAX]
            if statement.casefold() in seen:
                continue
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            answer = solve_statement(conn, statement, timeout=remaining)
            if can_check(answer):
                pending.append((statement, answer, min(level, 3)))
                seen.add(statement.casefold())
                if len(pending) == missing:
                    break

    remaining = deadline - monotonic()
    if len(pending) < missing and remaining > 0:
        prompt = (
            f"Составь {missing - len(pending)} похожих задания к этой задаче,"
            " по нарастающей сложности, с ДРУГИМИ числами.\n"
            f"Задача: {task['text']}\n\n"
            'Ответь ТОЛЬКО массивом JSON вида '
            '[{"statement": "...", "answer": "...", "difficulty": 1}] без пояснений.'
        )
        if seen:
            prompt += "\nПримеры, которые уже есть и повторять нельзя: " + "\n".join(sorted(seen))
        try:
            reply = ask(conn, "practice", [{"role": "user", "content": prompt}], max_tokens=700, timeout=remaining)
        except LLMUnavailable:
            pass
        else:
            pending.extend(
                (item["statement"], item["answer"], item["difficulty"])
                for item in _parse_items(reply.text)
            )
    return _keep_practice(
        conn, task_id, task["instance_key"], pending, moment, count, baseline=len(existing),
    )


def _practice_of(conn: sqlite3.Connection, task_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM practice_item WHERE task_id = ? ORDER BY difficulty, id", (task_id,)
        )
    )


def _keep_practice(
    conn: sqlite3.Connection,
    task_id: int,
    instance_key: str,
    items: list[tuple[str, str, int]],
    moment: datetime,
    count: int,
    *,
    baseline: int,
) -> list[sqlite3.Row]:
    """Записать составленные задания — если их не записал кто-то раньше.

    Проверка «заданий ещё нет» в начале `make_practice` и эта запись разделены
    вызовом модели на секунды: двойное нажатие «составить задания» проходило
    проверку дважды и оставляло два набора. Блокировку через сам вызов не
    протянуть (сетевое — вне транзакции), поэтому сверка повторяется здесь,
    под `BEGIN IMMEDIATE`: опоздавший запрос отдаёт уже записанное, а своё
    выбрасывает.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = _practice_of(conn, task_id)
        task = conn.execute("SELECT instance_key FROM task WHERE id = ?", (task_id,)).fetchone()
        if task is None or task["instance_key"] != instance_key:
            raise NotFound("Такой задачи нет.")
        if len(existing) != baseline:
            return existing
        seen = {row["statement"].casefold() for row in existing}
        added = 0
        for statement, answer, difficulty in items:
            if baseline + added == count:
                break
            if statement.casefold() in seen:
                continue
            conn.execute(
                "INSERT INTO practice_item (task_id, statement, answer, difficulty,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (task_id, statement, answer, difficulty, moment.isoformat()),
            )
            seen.add(statement.casefold())
            added += 1
    return _practice_of(conn, task_id)


def can_check(answer: str | None) -> bool:
    return bool(answer and numbers.same_answer(answer, answer) is True)


def _parse_items(
    text: str, *, max_statement: int = TASK_TEXT_MAX, max_answer: int = ANSWER_MAX,
) -> list[dict]:
    """Достать JSON-массив заданий из ответа модели. Битые записи отбрасываются.

    Модель охотно добавляет преамбулу и сноски. Ищем сам массив объектов.

    Формально корректный JSON ещё не значит подходящий: проверялся только
    truthy `statement`, после чего его резали как строку и звали `int()` на
    сложности. Ответ `[{"statement": 42, ...}]` давал `TypeError`, сложность
    «средняя» — `ValueError`, а отсутствующий `answer` — пустой эталон, из-за
    которого задание нельзя было ни проверить, ни решить. Всё это приходило от
    модели, а выглядело как пятисотка сервиса, поэтому типы проверяются здесь,
    до единой записи в базу.
    """
    decoder = json.JSONDecoder()
    for start in re.finditer(r"\[", text):
        try:
            items, _ = decoder.raw_decode(text, start.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(items, list) and any(isinstance(item, dict) for item in items):
            break
    else:
        return []

    clean: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        statement = item.get("statement")
        answer = item.get("answer")
        if not isinstance(statement, str) or not statement.strip():
            continue
        # Ответ приходит и числом: это не ошибка модели, а нормальный JSON.
        if isinstance(answer, bool) or not isinstance(answer, (str, int, float)):
            continue
        if isinstance(answer, float) and not math.isfinite(answer):
            continue
        stored_answer = str(answer).strip()
        if len(stored_answer) > max_answer or not can_check(stored_answer):
            continue
        difficulty = item.get("difficulty") or 1
        if isinstance(difficulty, float) and not math.isfinite(difficulty):
            difficulty = 1
        try:
            level = min(max(int(difficulty), 1), 3)
        except (TypeError, ValueError):
            level = 1
        clean.append(
            {
                "statement": statement.strip()[:max_statement],
                "answer": stored_answer,
                "difficulty": level,
            }
        )
    return clean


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

    if not can_check(item["answer"]):
        # Эталона нет: solver не решил упражнение из тетради. Это «сверить
        # нечем», а не «неверно» — теми же словами, что и разбор без эталона.
        # `correct` остаётся NULL, попытка не засчитывается: считать попытки
        # там, где сверки не было, значит наказывать за молчание solver'а.
        raise Invalid(NO_REFERENCE)

    given = clean_multiline_text(given, field="Ответ", max_length=ANSWER_MAX)
    correct = numbers.same_answer(given, item["answer"])
    if correct is None:
        raise Invalid(UNREADABLE)

    # Тема — до записи (у неё своя транзакция), а ответ и мастерство — одной:
    # сбой между двумя коммитами оставлял засчитанную попытку без мастерства.
    topic_id = ensure_topic(conn, item["subject_id"], item["chapter_id"])
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        recorded = conn.execute(
            "UPDATE practice_item SET given = ?, correct = ?, attempts = attempts + 1,"
            " answered_at = ? WHERE id = ? AND correct IS NOT 1 AND attempts < ?",
            (given, int(correct), today.isoformat(), item_id, PRACTICE_ATTEMPTS_MAX),
        )
        if recorded.rowcount != 1:
            # Между чтением и записью другой запрос мог решить задание или
            # потратить последнюю попытку. Мастерство ему уже начислено.
            raise Invalid("Это задание уже решено или попытки по нему закончились.")
        conn.execute(
            "INSERT OR IGNORE INTO practice_active_day (item_id, day) VALUES (?, ?)",
            (item_id, today.isoformat()),
        )
        if topic_id is not None:
            record_mastery(conn, child_id, topic_id, correct=correct, today=today)
    return correct


def task_for_practice_item(
    conn: sqlite3.Connection, item_id: int, child_id: int, moment: datetime
) -> int:
    """Задача для разбора конкретного похожего задания. Повтор открывает ту же.

    Экран предлагал «разбери это задание с помощником», но перехода не было, а
    открытый диалог относится к ИСХОДНОЙ задаче. Перепечатывать условие значило
    терять связь с практикой и добавлять ошибки ввода.

    Задача и ссылка на неё появляются атомарно, как у вопроса теста.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        item = conn.execute(
            "SELECT p.*, t.child_id, t.subject_id, t.chapter_id"
            " FROM practice_item p JOIN task t ON t.id = p.task_id WHERE p.id = ?",
            (item_id,),
        ).fetchone()
        if item is None or item["child_id"] != child_id:
            raise NotFound("Такого задания нет.")
        checkable = can_check(item["answer"])
        if item["correct"] == 1 or (checkable and item["attempts"] < PRACTICE_ATTEMPTS_MAX):
            raise Invalid("Разбор доступен после неудачных попыток проверить это задание.")
        if item["discussion_task_id"] is not None:
            return int(item["discussion_task_id"])
        task_id = add_task(
            conn, child_id, item["statement"], moment,
            subject_id=item["subject_id"], chapter_id=item["chapter_id"],
            answer=item["answer"] if checkable else None, commit=False,
        )
        conn.execute(
            "UPDATE practice_item SET discussion_task_id = ? WHERE id = ?",
            (task_id, item_id),
        )
    return task_id


def ensure_topic(
    conn: sqlite3.Connection, subject_id: int | None, chapter_id: int | None
) -> int | None:
    """Найти или создать тему под блокировкой записи."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        return _ensure_topic(conn, subject_id, chapter_id)


def _ensure_topic(
    conn: sqlite3.Connection, subject_id: int | None, chapter_id: int | None
) -> int | None:
    """Найти тему главы или общую тему внутри транзакции вызывающего кода."""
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

    general = int(chapter_id is None)
    found = conn.execute(
        "SELECT id FROM topic WHERE subject_id = ? AND chapter_id IS ? AND general = ?",
        (subject_id, chapter_id, general),
    ).fetchone()
    if found is not None:
        return int(found["id"])
    cursor = conn.execute(
        "INSERT INTO topic (subject_id, name, chapter_id, general) VALUES (?, ?, ?, ?)",
        (subject_id, name[:200], chapter_id, general),
    )
    return int(cursor.lastrowid)


# Какую долю верных ответов считать успешным подходом к теме. Три из пяти —
# не «выучил», но и не «не знает»: шаг вперёд заслужен, а дальше решит
# следующее повторение.
MASTERY_PASS_SHARE = 0.6


def update_mastery(
    conn: sqlite3.Connection, child_id: int, topic_id: int, *, correct: bool, today: date
) -> None:
    """Интервальное повторение: успех отодвигает тему, ошибка приближает.

    Считается ИТОГ подхода за день, а не каждый ответ по отдельности. Прежнее
    правило было несимметричным: успех двигал серию не чаще раза в сутки, а
    каждая ошибка уменьшала её отдельно и без такого ограничения. Из этого
    выходило две неправды об ученике. Первая ошибка ставила сегодняшнюю дату, и
    последующие верные ответы в тот же день серию уже не растили — итог зависел
    от порядка. А тест из пяти вопросов с пятью промахами снимал несколько
    ступеней разом: длинный тест наказывал сильнее короткого одним только
    числом вопросов.

    Теперь попытки дня копятся, и серия пересчитывается от того, какой она была
    на НАЧАЛО дня: доля верных выше порога — шаг вперёд, ниже — шаг назад, и
    ровно один шаг в любую сторону. Перестановка того же набора ответов итог не
    меняет. Отдельные попытки не теряются — они лежат в `quiz_item` и
    `practice_item`, здесь только сводка.

    Ошибка по-прежнему не обнуляет серию, а откатывает её на шаг: иначе один
    промах на хорошо знакомой теме возвращает её в ежедневную очередь и
    вытесняет то, что действительно шатко.

    Чтение счётчиков дня и запись — под одной блокировкой (`BEGIN IMMEDIATE`),
    как в `ensure_topic`: два одновременных ответа по одной теме оба читали
    одни и те же счётчики, и одна попытка молча терялась.
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        record_mastery(conn, child_id, topic_id, correct=correct, today=today)


def record_mastery(
    conn: sqlite3.Connection, child_id: int, topic_id: int, *, correct: bool, today: date
) -> None:
    """`update_mastery` внутри уже взятой `BEGIN IMMEDIATE`, без коммита.

    Для тех, кто записывает результат ответа: ответ и мастерство фиксируются
    вместе. Иначе сбой между двумя коммитами оставлял записанный ответ без
    мастерства, а повтор отвечал прежним результатом и не начислял ничего.
    """
    row = conn.execute(
        "SELECT streak, streak_before, day_date, day_right, day_total"
        " FROM mastery WHERE child_id = ? AND topic_id = ?",
        (child_id, topic_id),
    ).fetchone()
    fresh_day = row is None or row["day_date"] != today.isoformat()
    if fresh_day:
        # Точка отсчёта на сегодня — то, чем серия закончила вчера.
        before, right, total = (row["streak"] if row else 0), 0, 0
    else:
        before, right, total = row["streak_before"], row["day_right"], row["day_total"]

    max_streak = len(INTERVALS) - 1
    before = min(before, max_streak)
    right += int(bool(correct))
    total += 1
    streak = min(before + 1, max_streak) if right / total >= MASTERY_PASS_SHARE else max(before - 1, 0)
    level = "known" if streak >= 3 else ("shaky" if streak else "unknown")
    due = today + timedelta(days=INTERVALS[min(streak, len(INTERVALS) - 1)])

    conn.execute(
        "INSERT INTO mastery (child_id, topic_id, level, due_date, streak, updated_at,"
        " streak_before, day_date, day_right, day_total)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (child_id, topic_id) DO UPDATE SET level = excluded.level,"
        " due_date = excluded.due_date, streak = excluded.streak,"
        " updated_at = excluded.updated_at, streak_before = excluded.streak_before,"
        " day_date = excluded.day_date, day_right = excluded.day_right,"
        " day_total = excluded.day_total",
        (
            child_id,
            topic_id,
            level,
            due.isoformat(),
            streak,
            today.isoformat(),
            before,
            today.isoformat(),
            right,
            total,
        ),
    )


def due_topics(conn: sqlite3.Connection, child_id: int, today: date) -> list[sqlite3.Row]:
    """Темы на сегодняшнее пятиминутное повторение: шаткие и просроченные.

    Вместе с темой отдаются предмет и глава: без них список оставался списком —
    запустить повторение по просроченной теме было нечем, `make_quiz` умел
    только текущую главу.
    """
    return list(
        conn.execute(
            "SELECT m.*, t.name AS topic_name, t.chapter_id AS chapter_id,"
            " t.subject_id AS subject_id, s.name AS subject_name,"
            " CASE WHEN t.chapter_id IS NULL AND t.general = 0 THEN 'missing'"
            " WHEN b.outline_needs_review THEN 'outline' END AS repeat_blocked"
            " FROM mastery m JOIN topic t ON t.id = m.topic_id"
            " JOIN subject s ON s.id = t.subject_id"
            " LEFT JOIN chapter ch ON ch.id = t.chapter_id LEFT JOIN textbook b ON b.id = ch.textbook_id"
            " WHERE m.child_id = ? AND (m.due_date IS NULL OR m.due_date <= ?)"
            " AND (ch.id IS NULL OR ch.outline_retired = 0 OR b.outline_needs_review = 1)"
            " ORDER BY m.level = 'known', m.due_date LIMIT 5",
            (child_id, today.isoformat()),
        )
    )


def topic_of(conn: sqlite3.Connection, child_id: int, topic_id: int) -> sqlite3.Row:
    """Тема ребёнка по её идентификатору. Чужая — 404, как и чужая карточка."""
    row = conn.execute(
        "SELECT t.*, s.name AS subject_name FROM topic t"
        " JOIN subject s ON s.id = t.subject_id"
        " WHERE t.id = ? AND s.child_id = ?",
        (topic_id, child_id),
    ).fetchone()
    if row is None:
        raise NotFound("Такой темы нет.")
    return row


def recent_sessions(
    conn: sqlite3.Connection,
    child_id: int,
    limit: int = 20,
    *,
    offset: int = 0,
    only_open: bool = False,
) -> list[sqlite3.Row]:
    """Разборы ребёнка, от свежих к старым.

    `offset` — чтобы за короткий список на экране можно было заглянуть. Прежде
    его не было вовсе: ребёнок видел последние восемь разборов, родитель —
    двадцать пять, и незаконченный разбор недельной давности выпадал из
    навигации совсем — открыть его можно было, только угадав номер в адресе.

    `only_open` — незавершённые: именно они теряются первыми и именно к ним
    возвращаются.
    """
    query = (
        "SELECT s.*, t.text AS task_text,"
        " (SELECT COUNT(*) FROM message m WHERE m.session_id = s.id) AS turns,"
        " (SELECT COALESCE(SUM((m.guard_verdict = 'redacted') + m.guard_retried), 0)"
        "  FROM message m WHERE m.session_id = s.id) AS redacted"
        " FROM session s JOIN task t ON t.id = s.task_id"
        " WHERE s.child_id = ?"
    )
    if only_open:
        query += " AND s.ended_at IS NULL"
    return list(
        conn.execute(query + " ORDER BY s.id DESC LIMIT ? OFFSET ?", (child_id, limit, offset))
    )


def count_sessions(
    conn: sqlite3.Connection, child_id: int, *, only_open: bool = False
) -> int:
    """Сколько всего разборов. Нужно, чтобы «Показать ещё» знала, когда кончилось."""
    query = "SELECT COUNT(*) FROM session WHERE child_id = ?"
    if only_open:
        query += " AND ended_at IS NULL"
    return conn.execute(query, (child_id,)).fetchone()[0]
