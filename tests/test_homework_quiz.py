"""Домашние задания, тесты по текущей теме и мотивация."""

from datetime import UTC, date, datetime

import pytest

from app.errors import Invalid, NotFound
from app.llm import LLMUnavailable, Reply
from app.tutor.homework import (
    add_homework,
    answer_quiz_item,
    list_homework,
    make_quiz,
    quiz_items,
    quiz_score,
    set_homework_status,
)
from app.tutor.motivation import standing, streak_of
from app.tutor.store import add_task

NOW = datetime(2026, 9, 6, 18, 0, tzinfo=UTC)
TODAY = date(2026, 9, 6)


@pytest.fixture
def school(client, conn_factory, accounts):
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        yield {"conn": conn, "subject": subject}


def test_homework_is_listed_by_due_date(school):
    conn, subject = school["conn"], school["subject"]
    add_homework(conn, 1, subject, "2026-09-10", "Упражнение 45", NOW)
    add_homework(conn, 1, subject, "2026-09-08", "Параграф 12", NOW)

    assert [row["text"] for row in list_homework(conn, 1)] == ["Параграф 12", "Упражнение 45"]


def test_done_homework_can_be_hidden_but_is_not_deleted(school):
    conn, subject = school["conn"], school["subject"]
    homework_id = add_homework(conn, 1, subject, "2026-09-10", "Упражнение 45", NOW)

    set_homework_status(conn, homework_id, 1, "done")

    assert list_homework(conn, 1, only_open=True) == []
    assert len(list_homework(conn, 1)) == 1


def test_homework_of_another_child_is_not_touched(school):
    conn, subject = school["conn"], school["subject"]
    homework_id = add_homework(conn, 1, subject, "2026-09-10", "Упражнение 45", NOW)

    with pytest.raises(NotFound):
        set_homework_status(conn, homework_id, 999, "done")


def test_legacy_uncheckable_quiz_item_can_be_skipped_without_affecting_score(
    school, client, child_login,
):
    conn, subject = school["conn"], school["subject"]
    with conn:
        quiz_id = conn.execute(
            "INSERT INTO quiz (child_id, subject_id, created_at) VALUES (1, ?, ?)",
            (subject, NOW.isoformat()),
        ).lastrowid
        conn.execute(
            "INSERT INTO quiz_item (quiz_id, statement, answer, given, correct)"
            " VALUES (?, 'Дважды два', '4', '4', 1)", (quiz_id,),
        )
        item = conn.execute(
            "INSERT INTO quiz_item (quiz_id, statement, answer) VALUES (?, 'Запиши выражение', '2^3')",
            (quiz_id,),
        ).lastrowid

    child_login()
    before = client.get(f"/quiz/{quiz_id}").text
    assert "Этот вопрос нельзя проверить автоматически" in before
    assert f"/quiz/item/{item}/discuss" in before
    completed = client.post(f"/quiz/item/{item}/skip", data={"quiz_id": quiz_id})
    assert completed.status_code == 200 and "Верно 1 из 1" in completed.text
    late = client.post(
        f"/quiz/item/{item}", data={"quiz_id": quiz_id, "given": "8"},
        follow_redirects=False,
    )
    assert late.status_code == 400
    assert conn.execute("SELECT correct FROM quiz_item WHERE id = ?", (item,)).fetchone()[0] is None
    assert conn.execute("SELECT COUNT(*) FROM mastery").fetchone()[0] == 0


def test_homework_opens_a_real_session(client, child_login, school, monkeypatch):
    """Из задания открывается разбор — иначе это просто список дел."""
    monkeypatch.setattr(
        "app.tutor.store.ask", lambda *a, **k: Reply("Что известно?", "m", 1, 1, 0.0)
    )
    homework_id = add_homework(school["conn"], 1, school["subject"], "2026-09-10", "Упр. 45", NOW)
    child_login()

    opened = client.post(
        f"/homework/{homework_id}/discuss", data={"child_id": 1}, follow_redirects=False
    )

    assert opened.status_code == 303
    assert "/session/" in opened.headers["location"]
    with school["conn"] as conn:
        linked = conn.execute(
            "SELECT task_id FROM homework WHERE id = ?", (homework_id,)
        ).fetchone()["task_id"]
    assert linked is not None, "разбор должен остаться связан с домашкой"


def test_quiz_is_built_from_the_current_chapter(school, monkeypatch):
    """Вопросы по теме, которую проходят сейчас, а не по всей программе."""
    from app.textbooks.store import add_chapter, add_textbook, set_current_chapter

    conn, subject = school["conn"], school["subject"]
    book = add_textbook(conn, subject, "Математика 5")
    chapter = add_chapter(conn, book, "Деление с остатком", number="14")
    set_current_chapter(conn, book, chapter)

    seen = {}

    def fake_ask(conn_, role, messages, **kwargs):
        seen["prompt"] = messages[-1]["content"]
        return Reply('[{"statement": "17 : 5 — остаток?", "answer": "2"}]', "m", 1, 1, 0.0)

    monkeypatch.setattr("app.tutor.homework.ask", fake_ask)
    quiz_id = make_quiz(conn, 1, subject, NOW)

    assert "Деление с остатком" in seen["prompt"]
    assert [item["statement"] for item in quiz_items(conn, quiz_id)] == ["17 : 5 — остаток?"]


def test_quiz_answers_are_scored(school, monkeypatch):
    monkeypatch.setattr(
        "app.tutor.homework.ask",
        lambda *a, **k: Reply(
            '[{"statement": "2+2", "answer": "4"}, {"statement": "3+3", "answer": "6"}]',
            "m", 1, 1, 0.0,
        ),
    )
    conn = school["conn"]
    quiz_id = make_quiz(conn, 1, school["subject"], NOW)
    first, second = quiz_items(conn, quiz_id)

    assert answer_quiz_item(conn, first["id"], 1, "4", TODAY) is True
    assert answer_quiz_item(conn, second["id"], 1, "7", TODAY) is False
    assert quiz_score(conn, quiz_id) == (1, 2)


def test_quiz_without_a_model_is_a_readable_error(school, monkeypatch):
    def broken(*args, **kwargs):
        raise LLMUnavailable("нет связи")

    monkeypatch.setattr("app.tutor.homework.ask", broken)

    with pytest.raises(Invalid, match="не отвечает"):
        make_quiz(school["conn"], 1, school["subject"], NOW)


def _worked_on(conn, child_id, days):
    """Учебное действие ребёнка в каждый из этих дней — реплика в разборе."""
    task = add_task(conn, child_id, "Задача", NOW)
    session = conn.execute(
        "INSERT INTO session (child_id, task_id, started_at) VALUES (?, ?, ?)",
        (child_id, task, f"{days[0]}T09:00:00"),
    ).lastrowid
    for day in days:
        conn.execute(
            "INSERT INTO message (session_id, role, content, created_at)"
            " VALUES (?, 'child', 'Мой ответ: 15', ?)",
            (session, f"{day}T10:00:00"),
        )
    conn.commit()
    return task


def test_streak_survives_a_day_that_has_not_started_yet(school):
    """Сегодняшнее утро без занятий не обнуляет вчерашнюю серию."""
    conn = school["conn"]
    _worked_on(conn, 1, ("2026-09-04", "2026-09-05"))

    assert streak_of(conn, 1, TODAY) == 2, "серия считается от вчера, если сегодня ещё не занимались"


def test_streak_breaks_on_a_skipped_day(school):
    conn = school["conn"]
    _worked_on(conn, 1, ("2026-09-01", "2026-09-05"))

    assert streak_of(conn, 1, TODAY) == 1


def test_streak_counts_learning_not_opened_screens(school):
    """День активности — это учебное действие, а не открытый пустой разбор.

    Счёт по датам НАЧАЛА разборов врал в обе стороны: открыл экран и закрыл —
    день засчитан; провёл вечер за тестами — не засчитан ни одного.
    """
    conn = school["conn"]
    task = add_task(conn, 1, "Задача", NOW)
    conn.execute(
        "INSERT INTO session (child_id, task_id, started_at)"
        " VALUES (1, ?, '2026-09-05T10:00:00')",
        (task,),
    )
    conn.commit()
    assert streak_of(conn, 1, TODAY) == 0, "пустой открытый разбор — не занятие"

    quiz = conn.execute(
        "INSERT INTO quiz (child_id, subject_id, created_at) VALUES (1, ?, ?)",
        (school["subject"], NOW.isoformat()),
    ).lastrowid
    conn.execute(
        "INSERT INTO quiz_item (quiz_id, statement, answer, given, correct, answered_at)"
        " VALUES (?, '2+2', '4', '4', 1, '2026-09-05')",
        (quiz,),
    )
    conn.commit()
    assert streak_of(conn, 1, TODAY) == 1, "вечер за тестами — учебный день"


def test_family_goal_counts_everyone_not_one_child(school, conn_factory):
    """Цель общая: рейтинга между детьми разного возраста быть не должно."""
    from app.profile.store import add_child

    conn = school["conn"]
    other = add_child(conn, "Младший", grade=1, login="mladshiy", password="пароль", now=NOW)
    for child in (1, other):
        task = add_task(conn, child, "Задача", NOW)
        conn.execute(
            "INSERT INTO session (child_id, task_id, started_at, ended_at, outcome,"
            " outcome_source) VALUES (?, ?, '2026-09-06T10:00:00', '2026-09-06T10:30:00',"
            " 'solved', 'checked')",
            (child, task),
        )
    conn.commit()

    assert standing(conn, 1, TODAY).family_done == 2


def test_self_reported_solving_is_counted_apart_from_checked(school):
    """«Я решил сам» — полезное действие, но не измеренный результат.

    Прежде самоотчёт и проверенный ответ писались одним `outcome = 'solved'`,
    и родитель видел их одной цифрой «решено самим».
    """
    conn = school["conn"]
    for source in ("checked", "self_report"):
        task = add_task(conn, 1, "Задача", NOW)
        conn.execute(
            "INSERT INTO session (child_id, task_id, started_at, ended_at, outcome,"
            " outcome_source) VALUES (1, ?, '2026-09-06T10:00:00', '2026-09-06T10:30:00',"
            " 'solved', ?)",
            (task, source),
        )
    conn.commit()

    result = standing(conn, 1, TODAY)
    assert (result.solved, result.self_reported) == (1, 1)


def test_homework_screen_shows_tasks_and_streak(client, child_login, school):
    add_homework(school["conn"], 1, school["subject"], "2026-09-10", "Упражнение 45", NOW)
    child_login()

    page = client.get("/child/1/homework")

    assert page.status_code == 200
    assert "Упражнение 45" in page.text
    assert "дней подряд" in page.text


def test_homework_reads_current_chapters_for_all_visible_subjects_once(
    client, child_login, school, monkeypatch,
):
    from app.profile.store import add_subject
    from app.web import deps

    conn, math = school["conn"], school["subject"]
    physics = add_subject(conn, 1, "Физика", 2026)
    old_math = add_subject(conn, 1, "Математика", 2025)
    add_subject(conn, 1, "История", 2026)
    fractions = _with_chapter(conn, math, "Дроби", "Правило дробей.")
    motion = _with_chapter(conn, physics, "Движение", "Правило движения.")
    _with_chapter(conn, old_math, "Прошлый год", "Правило.")
    child_login()

    queries = []
    connect = deps.connect

    def traced_connect(path):
        conn = connect(path)
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(deps, "connect", traced_connect)
    response = client.get("/child/1/homework")
    assert response.status_code == 200
    chapters = response.context["chapters_of"]
    assert {subject: [row["id"] for row in rows] for subject, rows in chapters.items() if rows} == {
        math: [fractions], physics: [motion],
    }
    assert sum("ch.is_current = 1" in query for query in queries) == 1


def test_child_cannot_see_another_childs_homework(client, child_login, conn_factory, school):
    from app.profile.store import add_child

    with conn_factory() as conn:
        other = add_child(conn, "Другой", grade=2, login="drugoy", password="пароль", now=NOW)
    child_login()

    assert client.get(f"/child/{other}/homework").status_code == 404


def _with_chapter(conn, subject, title, text, current=1):
    from app.textbooks.store import add_textbook

    book = add_textbook(conn, subject, f"Книга «{title}»")
    chapter = conn.execute(
        "INSERT INTO chapter (textbook_id, title, text, is_current) VALUES (?, ?, ?, ?)"
        " RETURNING id",
        (book, title, text, current),
    ).fetchone()[0]
    conn.commit()
    return chapter


def test_quiz_is_asked_by_the_text_of_the_chapter(school, monkeypatch):
    """В запрос уходило только НАЗВАНИЕ главы — вопросы составлялись «по теме вообще».

    Содержание учебника не передавалось вовсе, поэтому «тест по главе» ею не был.
    """
    conn, subject = school["conn"], school["subject"]
    _with_chapter(conn, subject, "Дроби", "Числитель показывает, сколько долей взяли.")

    seen = []

    def fake_ask(conn_, role, messages, **kwargs):
        seen.append(messages[0]["content"])
        return Reply('[{"statement": "Что такое числитель?", "answer": "верх"}]', "m", 1, 1, 0.0)

    monkeypatch.setattr("app.tutor.homework.ask", fake_ask)
    make_quiz(conn, 1, subject, NOW)

    assert "Числитель показывает" in seen[0], "текст главы не уехал в запрос"


def test_two_current_chapters_are_not_merged_into_one_topic(school, monkeypatch):
    """Названия склеивались строкой, а все вопросы приписывались первой главе.

    Ответы по второй главе двигали мастерство первой, и «Где буксует»
    показывала не ту тему.
    """
    conn, subject = school["conn"], school["subject"]
    _with_chapter(conn, subject, "Дроби", "Про дроби.")
    second = _with_chapter(conn, subject, "Проценты", "Про проценты.")
    monkeypatch.setattr(
        "app.tutor.homework.ask",
        lambda *a, **k: Reply('[{"statement": "1 % от 100?", "answer": "1"}]', "m", 1, 1, 0.0),
    )

    with pytest.raises(Invalid, match="несколько текущих глав"):
        make_quiz(conn, 1, subject, NOW)

    quiz = make_quiz(conn, 1, subject, NOW, chapter_id=second)
    topic = conn.execute(
        "SELECT t.chapter_id FROM quiz_item qi JOIN topic t ON t.id = qi.topic_id"
        " WHERE qi.quiz_id = ?",
        (quiz,),
    ).fetchone()

    assert topic["chapter_id"] == second


def test_answering_a_quiz_question_twice_changes_nothing(school, monkeypatch):
    """Форма исчезает после ответа, но POST сервер принимал сколько угодно раз.

    Четыре одинаковых верных ответа давали серию 4 и откладывали повторение на
    месяц; после ошибки экран показывает эталон — и его можно было отправить
    ещё раз, заменив неверный результат верным.
    """
    conn, subject = school["conn"], school["subject"]
    _with_chapter(conn, subject, "Дроби", "Про дроби.")
    monkeypatch.setattr(
        "app.tutor.homework.ask",
        lambda *a, **k: Reply('[{"statement": "2+2", "answer": "4"}]', "m", 1, 1, 0.0),
    )
    [item] = quiz_items(conn, make_quiz(conn, 1, subject, NOW))

    assert answer_quiz_item(conn, item["id"], 1, "7", TODAY) is False
    # Тот же вопрос, теперь верным ответом: результат уже записан.
    assert answer_quiz_item(conn, item["id"], 1, "4", TODAY) is False
    assert answer_quiz_item(conn, item["id"], 1, "4", TODAY) is False

    row = conn.execute("SELECT given, correct FROM quiz_item WHERE id = ?", (item["id"],)).fetchone()
    assert (row["given"], row["correct"]) == ("7", 0)
    assert conn.execute("SELECT streak FROM mastery").fetchone()["streak"] == 0


def test_quiz_checks_and_stores_the_same_answer(school, monkeypatch):
    from app.validation import TITLE_MAX

    conn, subject = school["conn"], school["subject"]
    _with_chapter(conn, subject, "Дроби", "Про дроби.")
    monkeypatch.setattr(
        "app.tutor.homework.ask",
        lambda *a, **k: Reply('[{"statement": "2+2", "answer": "4"}]', "m", 1, 1, 0.0),
    )
    [item] = quiz_items(conn, make_quiz(conn, 1, subject, NOW))

    with pytest.raises(Invalid, match="длиннее"):
        answer_quiz_item(conn, item["id"], 1, "4" + " " * TITLE_MAX + "5", TODAY)
    assert quiz_items(conn, item["quiz_id"])[0]["answered_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM mastery").fetchone()[0] == 0

    assert answer_quiz_item(conn, item["id"], 1, "  4  ", TODAY) is True
    row = conn.execute("SELECT given, correct FROM quiz_item WHERE id = ?", (item["id"],)).fetchone()
    assert (row["given"], row["correct"]) == ("4", 1)


def test_a_failed_mastery_update_does_not_keep_the_answer(school, monkeypatch):
    """Ответ коммитился раньше мастерства.

    Сбой в мастерстве оставлял ответ записанным, повтор уходил в ранний выход
    «уже отвечено» — и тема не получала эту попытку никогда.
    """
    import sqlite3

    from app.tutor import homework

    conn, subject = school["conn"], school["subject"]
    _with_chapter(conn, subject, "Дроби", "Про дроби.")
    monkeypatch.setattr(
        "app.tutor.homework.ask",
        lambda *a, **k: Reply('[{"statement": "2+2", "answer": "4"}]', "m", 1, 1, 0.0),
    )
    [item] = quiz_items(conn, make_quiz(conn, 1, subject, NOW))

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(homework, "record_mastery", locked)
        with pytest.raises(sqlite3.OperationalError):
            answer_quiz_item(conn, item["id"], 1, "4", TODAY)

    answered = conn.execute(
        "SELECT answered_at FROM quiz_item WHERE id = ?", (item["id"],)
    ).fetchone()["answered_at"]
    assert answered is None, "ответ откатился вместе с мастерством"

    assert answer_quiz_item(conn, item["id"], 1, "4", TODAY) is True
    assert conn.execute("SELECT day_total FROM mastery").fetchone()["day_total"] == 1


def test_a_due_topic_can_actually_be_repeated(client, school, child_login, monkeypatch):
    """«Повторить сегодня» был списком названий без единого действия.

    `make_quiz` умел только текущую главу, а не ту, которую пора освежить, —
    цикл «задание по старой теме → повторить → следующий срок» не замыкался.
    """
    from app.tutor.store import ensure_topic, update_mastery

    conn, subject = school["conn"], school["subject"]
    chapter = _with_chapter(conn, subject, "Дроби", "Про дроби.", current=0)
    topic = ensure_topic(conn, subject, chapter)
    update_mastery(conn, 1, topic, correct=False, today=date(2026, 9, 1))
    monkeypatch.setattr(
        "app.tutor.homework.ask",
        lambda *a, **k: Reply('[{"statement": "2+2", "answer": "4"}]', "m", 1, 1, 0.0),
    )

    child_login()
    answer = client.post(f"/child/1/repeat/{topic}", follow_redirects=False)

    assert answer.status_code == 303
    assert "/quiz/" in answer.headers["location"]


def test_homework_can_be_corrected_and_cancelled(school):
    """Опечатку в сроке и снятое учителем задание нечем было выразить.

    Отменённое приходилось записывать как выполненное — неправда о работе
    ребёнка.
    """
    from app.tutor.homework import update_homework

    conn, subject = school["conn"], school["subject"]
    task = add_homework(conn, 1, subject, "2026-09-10", "Упражнение 45", NOW)

    update_homework(conn, task, 1, "2026-09-12", "Упражнение 46")
    set_homework_status(conn, task, 1, "cancelled")

    row = conn.execute("SELECT due_date, text, status FROM homework WHERE id = ?", (task,)).fetchone()
    assert (row["due_date"], row["text"], row["status"]) == ("2026-09-12", "Упражнение 46", "cancelled")
    assert list_homework(conn, 1, only_open=True) == []


def test_homework_of_another_child_is_refused(school, conn_factory):
    """Подставленный в форму чужой `subject_id` показывал чужой предмет."""
    from app.profile.store import add_child, add_subject

    conn = school["conn"]
    other = add_child(conn, "Младший", grade=1, login="ml", password="пароль", now=NOW)
    theirs = add_subject(conn, other, "Чтение", 2026)

    with pytest.raises(NotFound):
        add_homework(conn, 1, theirs, "2026-09-10", "Читать", NOW)


def test_a_marked_workbook_does_not_become_the_quiz_topic(school):
    """Тест «по одной главе» — по учебнику: в тетради страницы упражнений."""
    from app.textbooks.store import add_chapter, add_textbook, set_current_chapter
    from app.tutor.homework import current_chapters

    conn, subject = school["conn"], school["subject"]
    textbook = add_textbook(conn, subject, "Учебник")
    book_chapter = add_chapter(conn, textbook, "Дроби", number="12")
    set_current_chapter(conn, textbook, book_chapter)

    workbook = add_textbook(conn, subject, "Тетрадь", kind="workbook")
    work_chapter = add_chapter(conn, workbook, "Упражнения 1-20", number="1")
    set_current_chapter(conn, workbook, work_chapter)

    chapters = current_chapters(conn, subject)

    assert [row["title"] for row in chapters] == ["Дроби"]


def test_editing_the_statement_detaches_the_old_discussion(school):
    """«Разобрать» после правки условия открывала разбор ПРЕЖНЕГО текста.

    Задание правится, `task_id` оставался прежним, и кнопка обещала разобрать
    то, что написано в задании, а показывала другое. Правка одного срока связь
    не рвёт — условие то же самое.
    """
    from app.tutor.homework import link_homework_to_task, update_homework

    conn, subject = school["conn"], school["subject"]
    work = add_homework(conn, 1, subject, "2026-09-10", "2+2", NOW)
    task = add_task(conn, 1, "2+2", NOW, subject_id=subject)
    link_homework_to_task(conn, work, 1, task)

    # Срок поменялся, условие — нет: разбор остаётся тот же.
    update_homework(conn, work, 1, "2026-09-12", "2+2")
    assert conn.execute(
        "SELECT task_id FROM homework WHERE id = ?", (work,)
    ).fetchone()["task_id"] == task

    # А вот другое условие — это другая задача.
    update_homework(conn, work, 1, "2026-09-12", "3+3")
    assert conn.execute(
        "SELECT task_id FROM homework WHERE id = ?", (work,)
    ).fetchone()["task_id"] is None
    # Старый разбор не удалён: он остаётся в истории со своим условием.
    assert conn.execute("SELECT text FROM task WHERE id = ?", (task,)).fetchone()["text"] == "2+2"


def test_two_requests_to_discuss_a_quiz_item_share_one_task(school, monkeypatch):
    """Два одновременных «Разобрать» заводили две задачи на один вопрос.

    Оба запроса видели пустую ссылку, оба звали `add_task`, и второй `UPDATE`
    затирал первый: в базе оставалась задача, на которую не ссылалось ничего.
    Гонка воспроизводится так: пока первый запрос заводит задачу, второй
    успевает завести свою и записать ссылку.
    """
    import app.tutor.store as tutor_store
    from app.tutor.homework import task_for_quiz_item

    conn, subject = school["conn"], school["subject"]
    _with_chapter(conn, subject, "Дроби", "Про дроби.")
    monkeypatch.setattr(
        "app.tutor.homework.ask",
        lambda *a, **k: Reply('[{"statement": "2+2", "answer": "4"}]', "m", 1, 1, 0.0),
    )
    [item] = quiz_items(conn, make_quiz(conn, 1, subject, NOW))

    original = tutor_store.add_task
    rival = {}

    def racing_add_task(*args, **kwargs):
        if not rival:
            rival["task"] = original(*args, **kwargs)
            conn.execute(
                "UPDATE quiz_item SET discussion_task_id = ? WHERE id = ?",
                (rival["task"], item["id"]),
            )
            conn.commit()
        return original(*args, **kwargs)

    monkeypatch.setattr(tutor_store, "add_task", racing_add_task)

    assert task_for_quiz_item(conn, item["id"], 1, NOW) == rival["task"]
    assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 1
