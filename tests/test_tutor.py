"""Разбор задачи: лестница подсказок и страж, не дающий ответу утечь."""

from datetime import UTC, date, datetime, timedelta

import pytest

from app.errors import Invalid, NotFound
from app.llm import LLMUnavailable, Reply
from app.tutor import dialog, guard
from app.tutor.store import (
    ANSWER_ATTEMPTS_MAX,
    add_task,
    answer_practice,
    check_answer,
    due_topics,
    finish,
    hint,
    history,
    make_practice,
    solve,
    start_session,
    update_mastery,
)

NOW = datetime(2026, 9, 6, 18, 0, tzinfo=UTC)
TODAY = date(2026, 9, 6)


def test_late_hint_cannot_rewind_a_closed_session(lesson, conn_factory, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.tutor.store import session_of
    entered, release = Event(), Event()

    def delayed(conn, role, messages, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(2)
            return Reply("Старая подсказка", "m", 1, 1, 0)
        return Reply("Новая подсказка", "m", 1, 1, 0)

    monkeypatch.setattr("app.tutor.store.ask", delayed)
    def first():
        with conn_factory() as conn:
            return hint(conn, lesson["session"], 1, NOW)

    with ThreadPoolExecutor(max_workers=1) as executor:
        late = executor.submit(first)
        try:
            assert entered.wait(2)
            hint(lesson["conn"], lesson["session"], 1, NOW, advance=True)
            assert check_answer(lesson["conn"], lesson["session"], 1, "15", NOW) is True
        finally:
            release.set()
        assert late.result().verdict == "stale"
    row = session_of(lesson["conn"], lesson["session"], 1)
    assert (row["stage"], row["outcome"]) == (2, "solved")
    assert "Старая подсказка" not in [row["content"] for row in history(lesson["conn"], lesson["session"])]


def test_missing_reference_recovers_on_request_in_the_existing_session(
    lesson, client, child_login, monkeypatch, conn_factory,
):
    from app.web.routes_tutor import _begin
    conn = lesson["conn"]
    conn.execute("UPDATE task SET answer = NULL WHERE id = ?", (lesson["task"],))
    conn.commit()
    calls = []
    def flaky(conn, role, messages, **kwargs):
        calls.append(role)
        if role == "solver" and calls.count("solver") == 1:
            raise LLMUnavailable("временно недоступен")
        if role == "solver":
            with conn_factory() as other:
                assert solve(other, lesson["task"], NOW) is None
            return Reply("15", "m", 1, 1, 0)
        return Reply("Назови первый шаг", "m", 1, 1, 0)
    monkeypatch.setattr("app.tutor.store.ask", flaky)
    _begin(conn, 1, lesson["task"], NOW)
    assert len(history(conn, lesson["session"])) == 1
    _begin(conn, 1, lesson["task"], NOW)
    assert calls.count("solver") == 1
    child_login()
    retried = client.post(f"/session/{lesson['session']}/reference", follow_redirects=False)
    assert retried.status_code == 303
    assert check_answer(conn, lesson["session"], 1, "15", NOW) is True
    assert calls.count("solver") == 2
    assert conn.execute("SELECT COUNT(*) FROM session WHERE task_id = ?", (lesson["task"],)).fetchone()[0] == 1


def test_unknown_reference_is_not_retried_and_failures_are_bounded(lesson, monkeypatch):
    conn = lesson["conn"]
    conn.execute("UPDATE task SET answer = NULL WHERE id = ?", (lesson["task"],))
    conn.commit()
    calls = []
    def unknown(*a, **k):
        calls.append(1)
        return Reply("неизвестно", "m", 0, 0, 0)
    monkeypatch.setattr("app.tutor.store.ask", unknown)
    assert solve(conn, lesson["task"], NOW) is None
    assert solve(conn, lesson["task"], NOW) is None
    assert len(calls) == 1
    conn.execute("UPDATE task SET solve_state = 'pending', solve_attempts = 0 WHERE id = ?", (lesson["task"],))
    conn.commit()
    def offline(*a, **k):
        calls.append(1)
        raise LLMUnavailable("offline")
    monkeypatch.setattr("app.tutor.store.ask", offline)
    for _ in range(5):
        assert solve(conn, lesson["task"], NOW) is None
    assert len(calls) == 4
    assert solve(conn, lesson["task"], NOW + timedelta(minutes=6)) is None
    assert len(calls) == 5
    assert conn.execute("SELECT solve_attempts FROM task WHERE id = ?", (lesson["task"],)).fetchone()[0] == 1


def test_an_interrupted_last_reference_attempt_can_recover(lesson, monkeypatch):
    class Interrupted(BaseException):
        pass

    conn, task_id = lesson["conn"], lesson["task"]
    with conn:
        conn.execute("UPDATE task SET answer = NULL, solve_attempts = 2 WHERE id = ?", (task_id,))

    def interrupt(*args, **kwargs):
        raise Interrupted

    monkeypatch.setattr("app.tutor.store.ask", interrupt)
    with pytest.raises(Interrupted):
        solve(conn, task_id, NOW)
    assert solve(conn, task_id, NOW + timedelta(minutes=3)) is None
    monkeypatch.setattr("app.tutor.store.ask", lambda *a, **k: Reply("15", "m", 1, 1, 0))
    assert solve(conn, task_id, NOW + timedelta(minutes=6)) == "15"


def test_returning_reference_protects_delayed_hint_without_advancing(
    lesson, conn_factory, monkeypatch,
):
    conn, task_id = lesson["conn"], lesson["task"]
    with conn:
        conn.execute("UPDATE task SET answer = NULL WHERE id = ?", (task_id,))

    def delayed_reply(*args, **kwargs):
        with conn_factory() as other, other:
            other.execute("UPDATE task SET answer = '15' WHERE id = ?", (task_id,))
        return Reply("В корзине 15 яблок", "m", 1, 1, 0)

    monkeypatch.setattr("app.tutor.store.ask", delayed_reply)
    for _ in range(4):
        turn = hint(conn, lesson["session"], 1, NOW, advance=True)
        assert (turn.verdict, turn.stage) == ("redacted", 1)
    monkeypatch.setattr("app.tutor.store.ask", lambda *a, **k: Reply("Проверь первый шаг", "m", 1, 1, 0))
    assert hint(conn, lesson["session"], 1, NOW, advance=True).stage == 2


@pytest.mark.parametrize(("given", "expected"), [("2^3", "3^2"), ("2 < 3", "2 > 3"), ("не 15", "15"), ("двести один", "1")])
def test_bad_numeric_answers_do_not_improve_any_consumer(lesson, given, expected):
    from app.tutor.homework import answer_quiz_item
    conn = lesson["conn"]
    conn.execute("UPDATE task SET answer = ? WHERE id = ?", (expected, lesson["task"]))
    item = conn.execute("INSERT INTO practice_item (task_id, statement, answer, difficulty, created_at) VALUES (?, 'Задача', ?, 1, ?)", (lesson["task"], expected, NOW.isoformat())).lastrowid
    quiz = conn.execute("INSERT INTO quiz (child_id, created_at) VALUES (1, ?)", (NOW.isoformat(),)).lastrowid
    question = conn.execute("INSERT INTO quiz_item (quiz_id, statement, answer) VALUES (?, 'Задача', ?)", (quiz, expected)).lastrowid
    conn.commit()
    assert check_answer(conn, lesson["session"], 1, given, NOW) is not True
    for checking, record_id in [(answer_practice, item), (answer_quiz_item, question)]:
        try:
            assert checking(conn, record_id, 1, given, TODAY) is not True
        except Invalid:
            pass
    assert conn.execute("SELECT outcome FROM session WHERE id = ?", (lesson["session"],)).fetchone()[0] is None
    assert conn.execute("SELECT COUNT(*) FROM mastery").fetchone()[0] == 0


@pytest.fixture
def spy(monkeypatch):
    """Подменяет модель: быстрый набор не ходит в сеть.

    Заодно запоминает, что именно уехало в контекст, — на этом держится
    главная проверка: эталонный ответ модели не показывают вовсе.
    """
    calls = []

    def fake_ask(conn, role, messages, **kwargs):
        calls.append({"role": role, "messages": messages})
        return Reply(
            text=calls[-1].get("reply", "Что известно в задаче? Назови это своими словами."),
            model="gemma4:12b",
            tokens_in=10,
            tokens_out=20,
            cost=0.0,
        )

    monkeypatch.setattr("app.tutor.store.ask", fake_ask)
    return calls


@pytest.fixture
def lesson(client, conn_factory, accounts):
    """Задача с известным эталоном и начатый разбор у ребёнка #1."""
    with conn_factory() as conn:
        task_id = add_task(conn, 1, "Найди 3/4 от 20 яблок", NOW, answer="15")
        session_id = start_session(conn, 1, task_id, NOW)
        yield {"conn": conn, "task": task_id, "session": session_id}


def test_answer_never_reaches_the_model(lesson, spy):
    """Главная защита: эталон не кладётся в контекст, значит и утечь ему неоткуда."""
    hint(lesson["conn"], lesson["session"], 1, NOW)

    sent = " ".join(
        message["content"] for call in spy for message in call["messages"]
    )
    assert "15" not in sent, "эталонный ответ уехал в модель"
    assert "3/4 от 20" in sent, "а условие задачи, наоборот, нужно"


def test_hint_advances_the_ladder_only_when_asked(lesson, spy):
    conn, session = lesson["conn"], lesson["session"]

    hint(conn, session, 1, NOW)
    hint(conn, session, 1, NOW)
    assert conn.execute("SELECT stage FROM session WHERE id = ?", (session,)).fetchone()[0] == 1

    hint(conn, session, 1, NOW, advance=True)
    assert conn.execute("SELECT stage FROM session WHERE id = ?", (session,)).fetchone()[0] == 2


def test_ladder_stops_at_the_last_stage(lesson, spy):
    conn, session = lesson["conn"], lesson["session"]
    for _ in range(9):
        hint(conn, session, 1, NOW, advance=True)

    assert conn.execute("SELECT stage FROM session WHERE id = ?", (session,)).fetchone()[0] == dialog.LAST_STAGE


def test_reply_with_the_answer_is_replaced(lesson, monkeypatch):
    """Второй замок: модель угадала ответ сама — на экран он не попадёт."""
    monkeypatch.setattr(
        "app.tutor.store.ask",
        lambda *a, **k: Reply("Считаем: получается 15 яблок.", "gemma4:12b", 5, 5, 0.0),
    )

    turn = hint(lesson["conn"], lesson["session"], 1, NOW)

    assert turn.verdict == "redacted"
    assert "15" not in turn.text
    stored = history(lesson["conn"], lesson["session"])[-1]
    assert stored["guard_verdict"] == "redacted", "вердикт виден родителю"


def test_a_guard_retry_uses_the_same_context_without_its_rejected_draft(lesson, monkeypatch):
    calls = []

    def fake_ask(conn, role, messages, **kwargs):
        assert not conn.in_transaction
        calls.append(messages)
        text = "Ответ: **15**" if len(calls) == 1 else "Как записать условие короче?"
        return Reply(text, "m", 1, 2, 0)

    monkeypatch.setattr("app.tutor.store.ask", fake_ask)
    turn = hint(lesson["conn"], lesson["session"], 1, NOW)

    assert len(calls) == 2 and "Ответ: **15**" not in str(calls[1])
    assert turn.verdict == "clean"
    saved = history(lesson["conn"], lesson["session"])[-1]
    assert (saved["guard_retried"], saved["tokens"], saved["content"]) == (1, 6, turn.text)


def test_parent_actions_apply_to_stuck_session_without_revealing_reference(
    lesson, client, parent_login, child_login,
):
    conn, session = lesson["conn"], lesson["session"]
    finish(conn, session, 1, "gave_up", NOW)
    child_login()
    access = client.post(f"/session/{session}/reference-override", data={"answer": "13"})
    assert access.status_code == 403
    parent_login()
    override = client.post(
        f"/session/{session}/reference-override", data={"answer": "13"}, follow_redirects=False,
    )
    assert override.status_code == 303
    assert client.post(f"/session/{session}/confirm-parent", follow_redirects=False).status_code == 303
    row = conn.execute("SELECT outcome, outcome_source FROM session WHERE id = ?", (session,)).fetchone()
    assert (row["outcome"], row["outcome_source"]) == ("solved", "parent")
    assert conn.execute("SELECT answer FROM task WHERE id = ?", (lesson["task"],)).fetchone()[0] == "13"
    child_login()
    html = client.get(f"/session/{session}").text
    assert "Решено вместе со взрослым" in html
    assert "reference-override" not in html and 'value="13"' not in html


@pytest.mark.parametrize("reference", [None, "1 час 30 минут", "15"])
def test_unusable_checks_do_not_spend_attempts(lesson, reference):
    conn, session = lesson["conn"], lesson["session"]
    conn.execute("UPDATE task SET answer = ? WHERE id = ?", (reference, lesson["task"]))
    conn.commit()
    for _ in range(6):
        assert check_answer(conn, session, 1, "не знаю", NOW) is None
    conn.execute("UPDATE task SET answer = '15' WHERE id = ?", (lesson["task"],))
    conn.commit()
    assert check_answer(conn, session, 1, "15", NOW) is True


@pytest.mark.parametrize(("reply", "answer", "stage", "leaks"), [
    ("Ответ: 15", None, 3, True),
    ("Ответ: **15**", None, 1, True),
    ("Ответ = 15", None, 1, True),
    ("Ответ: $15$", None, 1, True),
    ("Ответ: **4**", "5", 1, True),
    ("В это слово нужно вставить букву а.", "а", 1, True),
    ("Ответ: а, б", "а, б", 1, True),
    ("У тебя выйдет 15 с остатком.", "15 см", 1, True),
    ("Значит х = 5.", "x = 5", 1, True),
    ("ответ = 5", "x = 5", 1, True),
    (r"Получим $\frac{3}{4}$.", "3/4", 1, True),
    (r"Это будет $50\%$.", "50%", 1, True),
    ("В задаче выходит 1\u00a0500!", "1500", 1, True),
    ("У тебя выйдет 1 1/2.", "1.5", 1, True),
    ("Выйдет –5.", "-5", 1, True),
    ("Это слово — береза.", "берёза", 1, True),
    ("Подумай, сколько яблок осталось?", "15 яблок", 1, False),
    ("Как перевести часы в минуты?", "8 часов", 1, False),
    ("Выбери шаг:\n1) сложить\n2) вычесть\n3) умножить", "2", 4, False),
    ("Выбери шаг:\n1) сложить\n2) посчитать 2 яблока", "2", 4, True),
    ("Слово является подлежащим", "подлежащее", 1, True),
    ("Назвали глаголом", "глагол", 1, True),
    ("Это в Древнем Египте", "Древний Египет", 1, True),
])
def test_guard_separates_school_notation_from_hint_structure(reply, answer, stage, leaks):
    assert guard.leaks_answer(reply, answer, stage=stage) is leaks


def test_model_failure_is_not_a_crash(lesson, monkeypatch):
    """Ollama лежит — разбор остаётся на экране, ребёнок видит человеческий текст."""
    def broken(*args, **kwargs):
        raise LLMUnavailable("помощник сейчас не отвечает")

    monkeypatch.setattr("app.tutor.store.ask", broken)

    turn = hint(lesson["conn"], lesson["session"], 1, NOW)

    assert turn.verdict == "error"
    assert "не отвечает" in turn.text


def test_child_cannot_open_someone_elses_session(lesson, conn_factory):
    with pytest.raises(NotFound):
        hint(lesson["conn"], lesson["session"], 999, NOW)


def test_answer_is_checked_locally_without_the_model(lesson):
    conn, session = lesson["conn"], lesson["session"]

    assert check_answer(conn, session, 1, "15", NOW) is True
    assert conn.execute("SELECT outcome FROM session WHERE id = ?", (session,)).fetchone()[0] == "solved"


def test_wrong_answer_does_not_end_the_session(lesson):
    conn, session = lesson["conn"], lesson["session"]

    assert check_answer(conn, session, 1, "12", NOW) is False
    assert conn.execute("SELECT ended_at FROM session WHERE id = ?", (session,)).fetchone()[0] is None


def test_decimal_comma_and_dot_are_the_same_answer(client, conn_factory, accounts):
    with conn_factory() as conn:
        task_id = add_task(conn, 1, "Сколько будет 3 : 2?", NOW, answer="1.5")
        session_id = start_session(conn, 1, task_id, NOW)

        assert check_answer(conn, session_id, 1, "1,5", NOW) is True


def test_practice_is_parsed_from_json_with_chatter_around_it(lesson, monkeypatch):
    """Модель охотно добавляет «Вот задания:» и ```json — разбор это переживает."""
    monkeypatch.setattr(
        "app.tutor.store.ask",
        lambda *a, **k: Reply(
            'Вот задания:\n```json\n[{"statement": "Найди 2/5 от 30", "answer": "12",'
            ' "difficulty": 1}]\n```\nУдачи!',
            "gemma4:12b", 5, 5, 0.0,
        ),
    )

    items = make_practice(lesson["conn"], lesson["task"], NOW)

    assert [item["statement"] for item in items] == ["Найди 2/5 от 30"]
    assert items[0]["answer"] == "12"


def test_practice_answers_are_checked(lesson, monkeypatch):
    monkeypatch.setattr(
        "app.tutor.store.ask",
        lambda *a, **k: Reply('[{"statement": "2/5 от 30", "answer": "12"}]', "m", 1, 1, 0.0),
    )
    [item] = make_practice(lesson["conn"], lesson["task"], NOW)

    assert answer_practice(lesson["conn"], item["id"], 1, "9", TODAY) is False
    assert answer_practice(lesson["conn"], item["id"], 1, "12", TODAY) is True


def test_practice_is_not_regenerated_twice(lesson, monkeypatch):
    """Второй заход не тратит модель заново: задания уже составлены."""
    calls = []

    def counting(*args, **kwargs):
        calls.append(1)
        return Reply('[{"statement": "2/5 от 30", "answer": "12"}]', "m", 1, 1, 0.0)

    monkeypatch.setattr("app.tutor.store.ask", counting)
    make_practice(lesson["conn"], lesson["task"], NOW)
    make_practice(lesson["conn"], lesson["task"], NOW)

    assert len(calls) == 1


def test_two_requests_for_practice_store_one_set(lesson, conn_factory, monkeypatch):
    """Двойное нажатие «составить задания» оставляло два набора.

    Оба запроса видели пустой список и оба ждали модель: проверка стояла до
    сетевого вызова, а запись после него ничего не сверяла.
    """
    neighbour = []

    def slow_model(*args, **kwargs):
        if not neighbour:
            # Второй запрос приходит, пока первый ждёт модель.
            neighbour.append(1)
            with conn_factory() as other:
                make_practice(other, lesson["task"], NOW)
        return Reply('[{"statement": "2/5 от 30", "answer": "12"}]', "m", 1, 1, 0.0)

    monkeypatch.setattr("app.tutor.store.ask", slow_model)

    items = make_practice(lesson["conn"], lesson["task"], NOW)

    assert len(items) == 1
    assert lesson["conn"].execute("SELECT COUNT(*) FROM practice_item").fetchone()[0] == 1


def test_mistake_moves_the_topic_closer_but_does_not_reset_it(client, conn_factory, accounts):
    """Ошибка не обнуляет прогресс — иначе один промах стирает месяц работы."""
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        topic = conn.execute(
            "INSERT INTO topic (subject_id, name) VALUES (?, 'Дроби') RETURNING id", (subject,)
        ).fetchone()[0]
        conn.commit()

        # Дни разные: серия измеряет воспроизведение через день и через
        # неделю, а не три верных ответа за один вечер.
        for shift in range(3):
            update_mastery(conn, 1, topic, correct=True, today=TODAY - timedelta(days=shift))
        assert conn.execute("SELECT level FROM mastery").fetchone()[0] == "known"

        update_mastery(conn, 1, topic, correct=False, today=TODAY)
        row = conn.execute("SELECT level, streak FROM mastery").fetchone()

    assert row["streak"] == 2, "серия откатилась на шаг, а не в ноль"
    assert row["level"] == "shaky"


def test_a_streak_grows_once_a_day_not_once_an_answer(client, conn_factory, accounts):
    """Пять верных ответов за вечер — это один успешный день, а не пять.

    Иначе одна серия заданий сразу отодвигала тему на месяц: «интервальное
    повторение» переставало измерять воспроизведение через день и через неделю.
    """
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        topic = conn.execute(
            "INSERT INTO topic (subject_id, name) VALUES (?, 'Дроби') RETURNING id", (subject,)
        ).fetchone()[0]
        conn.commit()

        for _ in range(5):
            update_mastery(conn, 1, topic, correct=True, today=TODAY)
        row = conn.execute("SELECT streak, due_date FROM mastery").fetchone()

    assert row["streak"] == 1
    assert row["due_date"] == (TODAY + timedelta(days=3)).isoformat()


def test_long_streak_does_not_hide_a_failed_review(client, conn_factory, accounts):
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        topic = conn.execute(
            "INSERT INTO topic (subject_id, name) VALUES (?, 'Дроби') RETURNING id", (subject,),
        ).fetchone()[0]
        conn.commit()
        for days_ago in range(6, 0, -1):
            update_mastery(conn, 1, topic, correct=True, today=TODAY - timedelta(days=days_ago))
        assert conn.execute("SELECT streak FROM mastery").fetchone()[0] == 4
        # У старых данных серия могла быть больше верхней ступени.
        conn.execute("UPDATE mastery SET streak = 10")
        conn.commit()
        update_mastery(conn, 1, topic, correct=False, today=TODAY)
        row = conn.execute("SELECT streak, due_date FROM mastery").fetchone()
    assert (row["streak"], row["due_date"]) == (3, (TODAY + timedelta(days=16)).isoformat())


def test_due_topics_are_the_ones_to_repeat_today(client, conn_factory, accounts):
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        topic = conn.execute(
            "INSERT INTO topic (subject_id, name) VALUES (?, 'Дроби') RETURNING id", (subject,)
        ).fetchone()[0]
        conn.commit()
        update_mastery(conn, 1, topic, correct=False, today=date(2026, 9, 1))

        assert [row["topic_name"] for row in due_topics(conn, 1, TODAY)] == ["Дроби"]
        assert due_topics(conn, 1, date(2026, 8, 30)) == []


def test_solver_fills_the_reference_answer_without_touching_the_dialog(
    client, conn_factory, accounts, monkeypatch
):
    """Эталон приходит отдельной ролью и в контекст разбора не попадает.

    Без него не работало ничего, что на нём держится: «Проверить» молчала,
    исход `solved` был недостижим, а страж сводился к поиску слова «ответ»
    рядом с числом.
    """
    seen = []

    def by_role(conn, role, messages, **kwargs):
        seen.append(role)
        text = "15" if role == "solver" else "Что известно в задаче?"
        return Reply(text, "gemma4:12b", 5, 5, 0.0)

    monkeypatch.setattr("app.tutor.store.ask", by_role)
    with conn_factory() as conn:
        task = add_task(conn, 1, "Найди 3/4 от 20 яблок", NOW)

        assert solve(conn, task) == "15"
        assert conn.execute(
            "SELECT answer FROM task WHERE id = ?", (task,)
        ).fetchone()[0] == "15"
    assert seen == ["solver"], "диалог за эталоном не ходит"


def test_unsolvable_task_leaves_no_reference_instead_of_a_wrong_one(
    client, conn_factory, accounts, monkeypatch
):
    """«Неизвестно» от модели — это отсутствие эталона, а не эталон «неизвестно».

    Иначе сверка объявила бы неверным любое решение ребёнка.
    """
    monkeypatch.setattr(
        "app.tutor.store.ask", lambda *a, **k: Reply("неизвестно", "m", 1, 1, 0.0)
    )
    with conn_factory() as conn:
        task = add_task(conn, 1, "Нарисуй, как ты понял задачу", NOW)

        assert solve(conn, task) is None
        assert conn.execute("SELECT answer FROM task WHERE id = ?", (task,)).fetchone()[0] is None


def test_every_answer_gets_a_spoken_verdict(lesson):
    """Кнопка «Проверить» не молчит: верно, неверно или «сверять нечем».

    Раньше она добавляла в разбор «Мой ответ: 15» и не отвечала ничем.
    """
    conn, session = lesson["conn"], lesson["session"]

    check_answer(conn, session, 1, "12", NOW)
    said = [row["content"] for row in history(conn, session) if row["role"] == "helper"]

    assert said and "не сходится" in said[-1]
    assert "15" not in said[-1], "неверный ответ не повод назвать верный"


def test_task_without_a_reference_says_so_instead_of_staying_silent(
    client, conn_factory, accounts
):
    with conn_factory() as conn:
        task = add_task(conn, 1, "Опиши своими словами", NOW)
        session = start_session(conn, 1, task, NOW)

        assert check_answer(conn, session, 1, "как-то так", NOW) is None
        last = history(conn, session)[-1]

    assert last["role"] == "helper"
    assert "сверить не с чем" in last["content"]


def test_guessing_is_stopped_after_a_few_tries(lesson):
    """Сверка мгновенная и бесплатная — без границы ответ подбирается перебором.

    Проверяется именно отказ сверять, а не формулировка реплики: прежний
    счётчик только менял текст, а восьмой ответ сверялся как первый — верный
    ответ после перебора засчитывался, и разбор объявлялся решённым.
    """
    conn, session = lesson["conn"], lesson["session"]

    for attempt in range(ANSWER_ATTEMPTS_MAX):
        assert check_answer(conn, session, 1, str(attempt), NOW) is False

    # Эталон этой задачи — «15», и он больше не засчитывается.
    assert check_answer(conn, session, 1, "15", NOW) is None
    assert conn.execute(
        "SELECT outcome FROM session WHERE id = ?", (session,)
    ).fetchone()["outcome"] is None
    assert "сверять я их больше не буду" in history(conn, session)[-1]["content"]


def test_a_note_with_the_answer_prefix_does_not_spend_an_attempt(lesson, spy):
    conn, session = lesson["conn"], lesson["session"]
    for _ in range(ANSWER_ATTEMPTS_MAX):
        hint(conn, session, 1, NOW, child_note="Мой ответ: не знаю, что делать дальше.")

    assert check_answer(conn, session, 1, "15", NOW) is True


def test_explain_again_keeps_the_note_in_the_history(lesson, client, child_login, spy):
    conn, session = lesson["conn"], lesson["session"]
    child_login()
    note = "Не понимаю, откуда взялся знаменатель."
    response = client.post(f"/session/{session}/confused", data={"note": note}, follow_redirects=False)

    assert response.status_code == 303
    assert [(row["role"], row["content"]) for row in history(conn, session)][0] == ("child", note)
    assert conn.execute("SELECT confusions FROM session WHERE id = ?", (session,)).fetchone()[0] == 1
    context = str(spy[0]["messages"])
    assert note in context and "по-другому и проще" in context


def test_telling_how_you_counted_opens_the_check_again(lesson, spy):
    """Рассказ о ходе решения — путь продолжения после исчерпанного перебора.

    Без него единственным выходом из разбора оставалась бы кнопка «я застрял»:
    ребёнок, который действительно решил задачу с шестой попытки, не мог этого
    показать ничем.
    """
    conn, session = lesson["conn"], lesson["session"]
    for attempt in range(ANSWER_ATTEMPTS_MAX):
        check_answer(conn, session, 1, str(attempt), NOW)

    hint(conn, session, 1, NOW, child_note="Я делил столбиком и потерял ноль")

    assert check_answer(conn, session, 1, "15", NOW) is True


def test_a_dot_is_not_a_story_of_the_solution(lesson, spy):
    """Счёт попыток сбрасывала любая реплика — хватало «.» в «сказать помощнику».

    Повтор уже рассказанного тоже не новый рассказ: иначе одна фраза,
    вставленная заново, открывала проверку раз за разом.
    """
    conn, session = lesson["conn"], lesson["session"]
    for attempt in range(ANSWER_ATTEMPTS_MAX):
        check_answer(conn, session, 1, str(attempt), NOW)

    hint(conn, session, 1, NOW, child_note=".")
    assert check_answer(conn, session, 1, "15", NOW) is None

    hint(conn, session, 1, NOW, child_note="Я делил столбиком и потерял ноль")
    for attempt in range(ANSWER_ATTEMPTS_MAX):
        check_answer(conn, session, 1, str(attempt), NOW)
    hint(conn, session, 1, NOW, child_note="я делил столбиком  и потерял ноль")
    assert check_answer(conn, session, 1, "15", NOW) is None


def test_explain_differently_does_not_refresh_answer_attempts(lesson, spy):
    from app.tutor.store import CONFUSED_NOTE, finish

    conn, session = lesson["conn"], lesson["session"]
    for attempt in range(ANSWER_ATTEMPTS_MAX):
        check_answer(conn, session, 1, str(attempt), NOW)
    hint(conn, session, 1, NOW, child_note=CONFUSED_NOTE, confused=True)
    assert check_answer(conn, session, 1, "15", NOW) is None

    finish(conn, session, 1, "gave_up", NOW)
    with pytest.raises(Invalid, match="закончен"):
        hint(conn, session, 1, NOW, child_note=CONFUSED_NOTE, confused=True)
    assert conn.execute("SELECT confusions FROM session WHERE id = ?", (session,)).fetchone()[0] == 1

@pytest.mark.parametrize("second", ["15", "17"])
def test_a_double_check_scores_the_topic_once(client, conn_factory, accounts, second):
    """Двойное нажатие «Проверить» засчитывало теме один верный ответ дважды.

    Второе соединение не может записать ответ или реплику после закрытия.
    """
    from app.profile.store import add_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        chapter = add_chapter(conn, add_textbook(conn, subject, "Математика 5"), "Дроби")
        task = add_task(
            conn, 1, "Найди 3/4 от 20", NOW, subject_id=subject, chapter_id=chapter,
            answer="15",
        )
        session = start_session(conn, 1, task, NOW)
        assert check_answer(conn, session, 1, "15", NOW) is True
        with conn_factory() as other, pytest.raises(Invalid, match="закончен"):
            check_answer(other, session, 1, second, NOW)

        totals = conn.execute("SELECT day_right, day_total FROM mastery").fetchone()
        assert len(history(conn, session)) == 2

    assert (totals["day_right"], totals["day_total"]) == (1, 1)


def test_error_saving_feedback_rolls_back_both_answer_and_result(lesson):
    import sqlite3

    conn, session = lesson["conn"], lesson["session"]
    conn.execute(
        "CREATE TEMP TRIGGER fail_feedback BEFORE INSERT ON message WHEN new.role = 'helper'"
        " BEGIN SELECT raise(ABORT, 'feedback save failed'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="feedback save failed"):
        check_answer(conn, session, 1, "15", NOW)
    assert not history(conn, session)
    assert conn.execute("SELECT ended_at FROM session WHERE id = ?", (session,)).fetchone()[0] is None


def test_a_solved_task_puts_its_topic_into_mastery(client, conn_factory, accounts):
    """Тема — это отмеченная глава: таблица `topic` наполняется разбором.

    Раньше в неё не писал никто, и экран «Где буксует» был пуст навсегда, хотя
    рядом стояло обещание «темы появятся, когда разберём первые задачи».
    """
    from app.profile.store import add_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        chapter = add_chapter(conn, add_textbook(conn, subject, "Математика 5"), "Дроби")
        task = add_task(
            conn, 1, "Найди 3/4 от 20", NOW, subject_id=subject, chapter_id=chapter,
            answer="15",
        )
        session = start_session(conn, 1, task, NOW)

        check_answer(conn, session, 1, "15", NOW)
        level = conn.execute(
            "SELECT m.level, t.name FROM mastery m JOIN topic t ON t.id = m.topic_id"
            " WHERE m.child_id = 1"
        ).fetchone()
        # Верный ответ отодвигает тему на три дня — раньше её повторять незачем.
        soon = [row["topic_name"] for row in due_topics(conn, 1, TODAY + timedelta(days=3))]

    assert (level["name"], level["level"]) == ("Дроби", "shaky")
    assert soon == ["Дроби"]


def test_practice_attempts_run_out(lesson, monkeypatch):
    """Иначе очки за практику набираются перебором, а не решением."""
    monkeypatch.setattr(
        "app.tutor.store.ask",
        lambda *a, **k: Reply('[{"statement": "2/5 от 30", "answer": "12"}]', "m", 1, 1, 0.0),
    )
    [item] = make_practice(lesson["conn"], lesson["task"], NOW)

    for wrong in ("1", "2", "3"):
        answer_practice(lesson["conn"], item["id"], 1, wrong, TODAY)

    with pytest.raises(Invalid):
        answer_practice(lesson["conn"], item["id"], 1, "12", TODAY)


# --- страж отдельно, без базы ---

@pytest.mark.parametrize(
    ("reply", "answer", "leaks"),
    [
        ("Получается 15 яблок", "15", True),
        ("В задаче 20 яблок, подумай о четвертях", "15", False),
        ("Раздели 150 на 10", "15", False),
        ("Это 1,5 метра", "1.5", True),
        ("Здесь подлежащее — главное слово", "подлежащее", True),
        ("Ищи главное слово в предложении", "подлежащее", False),
        ("Ответ: 42", None, True),
        # Типографский минус (U+2212) — так пишут модели и учебники.
        ("Ответ: −5", None, True),
        ("А что если посчитать по частям?", None, False),
    ],
)
def test_guard_catches_the_answer_and_lets_hints_through(reply, answer, leaks):
    assert guard.leaks_answer(reply, answer) is leaks


@pytest.mark.parametrize(("reply", "answer"), [
    ("Ответ: да", "да"),
    ("Правильное слово: ёж", "ёж"),
    ("x = 3 + 1 = 4", "x=4"),
    ("Взяли 1/2 %", "0,005"),
])
def test_guard_filters_short_answers_and_math_results(reply, answer):
    assert guard.screen(reply, answer, stage=2)[1] == "redacted"


def test_a_foreign_subject_does_not_open_another_childs_chapter(
    client, conn_factory, accounts
):
    """Изоляция контуров ломалась через связанную запись, а не через адрес.

    Внешний ключ подтверждает, что предмет существует, а не что он этого
    ребёнка. Подставленный в форму `subject_id` второго ученика проходил
    насквозь, и текст ЕГО текущей главы уезжал в контекст модели.
    """
    from app.profile.store import add_child, add_subject

    with conn_factory() as conn:
        other = add_child(conn, "Младший", grade=2, login="mlad", password="пароль", now=NOW)
        theirs = add_subject(conn, other, "Математика", 2026)

        with pytest.raises(NotFound):
            add_task(conn, 1, "Задача", NOW, subject_id=theirs)

        assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 0


def test_a_foreign_chapter_is_refused_too(client, conn_factory, accounts):
    """Глава проверяется цепочкой `chapter → textbook → subject`."""
    from app.profile.store import add_child, add_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        mine = add_subject(conn, 1, "Математика", 2026)
        other = add_child(conn, "Младший", grade=2, login="mlad2", password="пароль", now=NOW)
        book = add_textbook(conn, add_subject(conn, other, "Математика", 2026), "Их учебник")
        theirs = add_chapter(conn, book, "Дроби")

        with pytest.raises(NotFound):
            add_task(conn, 1, "Задача", NOW, subject_id=mine, chapter_id=theirs)


@pytest.mark.parametrize(
    "body",
    [
        '[{"statement": 42, "answer": "15"}]',
        '[{"statement": "2+2"}]',
        '{"statement": "2+2", "answer": "4"}',
        '["2+2"]',
    ],
)
def test_broken_model_json_does_not_crash_practice(lesson, monkeypatch, body):
    """Формально корректный JSON ещё не значит подходящий.

    Проверялся только truthy `statement`, после чего его резали как строку и
    звали `int()` на сложности: `TypeError`, `ValueError` и пустой эталон
    приходили от модели, а выглядели как пятисотка сервиса.
    """
    monkeypatch.setattr(
        "app.tutor.store.ask", lambda *a, **k: Reply(body, "gemma4:12b", 1, 1, 0.0)
    )
    conn = lesson["conn"]

    assert make_practice(conn, lesson["task"], NOW) == []
    assert conn.execute("SELECT COUNT(*) FROM practice_item").fetchone()[0] == 0


def test_a_wordy_difficulty_does_not_lose_the_task(lesson, monkeypatch):
    """Сложность «средняя» — не повод выбросить годное задание.

    Прежде она давала `ValueError` внутри `int()` и роняла запрос целиком.
    """
    monkeypatch.setattr(
        "app.tutor.store.ask",
        lambda *a, **k: Reply(
            '[{"statement": "2+2", "answer": 4, "difficulty": "средняя"}]', "m", 1, 1, 0.0
        ),
    )

    [item] = make_practice(lesson["conn"], lesson["task"], NOW)

    assert (item["statement"], item["answer"], item["difficulty"]) == ("2+2", "4", 1)


def test_fill_practice_keeps_the_first_answer_and_both_days(lesson, monkeypatch):
    from app.tutor.motivation import streak_of

    replies = iter([
        '[{"statement":"2+2","answer":"4","difficulty":1e999},{"statement":"5+5","answer":"2^3"}]',
        '[{"statement":"2+2","answer":"4"},{"statement":"3+3","answer":"6"},{"statement":"4+4","answer":"8"}]',
    ])
    monkeypatch.setattr("app.tutor.store.ask", lambda *a, **k: Reply(next(replies), "m", 1, 1, 0))
    conn, task_id = lesson["conn"], lesson["task"]
    [first] = make_practice(conn, task_id, NOW)
    assert not answer_practice(conn, first["id"], 1, "5", TODAY)
    added = make_practice(conn, task_id, NOW, fill=True)
    assert len(added) == 3 and added[0]["id"] == first["id"]
    assert added[0]["attempts"] == 1
    tomorrow = TODAY + timedelta(days=1)
    assert answer_practice(conn, first["id"], 1, "4", tomorrow)
    assert streak_of(conn, 1, tomorrow) == 2


def test_a_practice_item_can_be_discussed_on_its_own(lesson, spy):
    """«Разбери это задание с помощником» стало переходом, а не надписью.

    Открытый диалог относится к исходной задаче, а ребёнок застрял на другом
    примере: перепечатывание условия теряло связь с практикой.
    """
    from app.tutor.store import task_for_practice_item

    conn = lesson["conn"]
    item = conn.execute(
        "INSERT INTO practice_item (task_id, statement, answer, difficulty, created_at)"
        " VALUES (?, 'Найди 3/4 от 40', '30', 1, ?) RETURNING id",
        (lesson["task"], NOW.isoformat()),
    ).fetchone()[0]
    conn.commit()

    with pytest.raises(Invalid):
        task_for_practice_item(conn, item, 1, NOW)
    for wrong in ("1", "2", "3"):
        assert answer_practice(conn, item, 1, wrong, TODAY) is False
    task_id = task_for_practice_item(conn, item, 1, NOW)
    again = task_for_practice_item(conn, item, 1, NOW)

    assert task_id == again, "повторное нажатие открывает тот же разбор"
    row = conn.execute("SELECT text, answer FROM task WHERE id = ?", (task_id,)).fetchone()
    # Эталон уже известен — модель придумала его вместе с условием.
    assert (row["text"], row["answer"]) == ("Найди 3/4 от 40", "30")


def test_two_requests_to_discuss_one_item_open_one_task(lesson, conn_factory):
    """Два одновременных «разобрать это задание» заводили две задачи.

    Оба видели пустую ссылку, и второй `UPDATE` затирал первый: одна из задач
    оставалась без связи с заданием и не была видна нигде.
    """
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.tutor import store

    conn = lesson["conn"]
    item = conn.execute(
        "INSERT INTO practice_item (task_id, statement, answer, difficulty, created_at, attempts, correct)"
        " VALUES (?, 'Найди 3/4 от 40', '30', 1, ?, 3, 0) RETURNING id",
        (lesson["task"], NOW.isoformat()),
    ).fetchone()[0]
    conn.commit()
    ready = Barrier(2, timeout=1)

    def discuss(_):
        with conn_factory() as other:
            ready.wait()
            return store.task_for_practice_item(other, item, 1, NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(discuss, range(2))
    assert first == second, "опоздавший открывает задачу того, кто успел"
    assert conn.execute(
        "SELECT COUNT(*) FROM task WHERE text = 'Найди 3/4 от 40'"
    ).fetchone()[0] == 1


def test_a_book_of_another_child_is_not_found(client, conn_factory, accounts):
    """Внешний ключ подтверждает, что книга есть, а не что она этого ребёнка."""
    from app.profile.store import add_child, add_subject
    from app.textbooks.store import add_textbook
    from app.tutor.store import own_book

    moment = datetime(2026, 9, 15, 8, 0, tzinfo=UTC)
    with conn_factory() as conn:
        add_child(conn, "Младший", grade=1, login="doch", password="пароль-дочери", now=moment)
        stranger = add_subject(conn, 2, "Математика", year=2026)
        book = add_textbook(conn, stranger, "Чужая тетрадь", kind="workbook")

        with pytest.raises(NotFound):
            own_book(conn, 1, book)
        assert own_book(conn, 2, book)["id"] == book
        assert own_book(conn, 1, None) is None


def test_the_textbook_comes_before_the_workbook_in_the_prompt():
    """Учебник — источник правила, тетрадь — где сейчас упражняются."""
    request = dialog.build(
        stage=2,
        grade=5,
        task_text="Сложи 2 и 3",
        history=[],
        chapter_text="Правило сложения дробей",
        workbook_text="Упражнение 5. Сложи числа.",
    )
    system = request.messages[0]["content"]

    assert system.index("Правило сложения дробей") < system.index("Упражнение 5")


def test_the_workbook_text_is_cut_short():
    request = dialog.build(
        stage=1,
        grade=5,
        task_text="Задача",
        history=[],
        workbook_text="я" * (dialog.WORKBOOK_TEXT_LIMIT + 500),
    )

    assert "я" * dialog.WORKBOOK_TEXT_LIMIT in request.messages[0]["content"]
    assert "я" * (dialog.WORKBOOK_TEXT_LIMIT + 1) not in request.messages[0]["content"]


def test_service_messages_are_not_the_childs_words():
    request = dialog.build(
        stage=2,
        grade=5,
        task_text="Сложи числа",
        history=[
            ("child", "Я сначала складываю десятки"),
            ("system", "Страж убрал подсказку"),
            ("parent", "Попробуй нарисовать десятки"),
            ("helper", "Какие десятки ты видишь?"),
        ],
    )

    assert request.messages[2:-1] == [
        {"role": "user", "content": "Я сначала складываю десятки"},
        {"role": "user", "content": "Взрослый объяснил ребёнку: Попробуй нарисовать десятки"},
        {"role": "assistant", "content": "Какие десятки ты видишь?"},
    ]


@pytest.mark.parametrize("model_answer", ["16", "неизвестно"])
def test_a_late_solver_keeps_the_reference_already_written(
    lesson, conn_factory, monkeypatch, model_answer
):
    conn = lesson["conn"]
    task = add_task(conn, 1, "Сложи 7 и 8", NOW)

    def reply_after_neighbour(conn_, *args, **kwargs):
        assert not conn_.in_transaction, "модель не должна держать блокировку базы"
        with conn_factory() as other:
            other.execute("UPDATE task SET answer = '15' WHERE id = ?", (task,))
            other.commit()
        return Reply(model_answer, "m", 1, 1, 0.0)

    monkeypatch.setattr("app.tutor.store.ask", reply_after_neighbour)

    assert solve(conn, task) == "15"
    assert conn.execute("SELECT answer FROM task WHERE id = ?", (task,)).fetchone()[0] == "15"


@pytest.mark.parametrize("neighbour_answer", ["9", "12"])
def test_only_one_request_can_use_the_last_practice_attempt(
    lesson, conn_factory, monkeypatch, neighbour_answer
):
    from app.profile.store import add_subject
    from app.tutor import store

    conn = lesson["conn"]
    subject = add_subject(conn, 1, "Математика", 2026)
    conn.execute("UPDATE task SET subject_id = ? WHERE id = ?", (subject, lesson["task"]))
    item = conn.execute(
        "INSERT INTO practice_item (task_id, statement, answer, difficulty, attempts, created_at)"
        " VALUES (?, 'Сложи 6 и 6', '12', 1, ?, ?) RETURNING id",
        (lesson["task"], store.PRACTICE_ATTEMPTS_MAX - 1, NOW.isoformat()),
    ).fetchone()[0]
    conn.commit()
    real_ensure = store.ensure_topic
    neighbour = []

    def ensure_after_neighbour(*args, **kwargs):
        if not neighbour:
            neighbour.append(True)
            with conn_factory() as other:
                store.answer_practice(other, item, 1, neighbour_answer, TODAY)
        return real_ensure(*args, **kwargs)

    monkeypatch.setattr(store, "ensure_topic", ensure_after_neighbour)

    with pytest.raises(Invalid):
        store.answer_practice(conn, item, 1, "7", TODAY)

    row = conn.execute("SELECT * FROM practice_item WHERE id = ?", (item,)).fetchone()
    assert (row["given"], row["attempts"], row["correct"]) == (
        neighbour_answer, store.PRACTICE_ATTEMPTS_MAX, int(neighbour_answer == "12")
    )
    assert conn.execute("SELECT day_total FROM mastery").fetchone()[0] == 1


def test_practice_checks_and_stores_the_same_answer(lesson, monkeypatch):
    from app.tutor.store import ANSWER_MAX

    monkeypatch.setattr(
        "app.tutor.store.ask",
        lambda *a, **k: Reply('[{"statement": "2/5 от 30", "answer": "12"}]', "m", 1, 1, 0.0),
    )
    conn = lesson["conn"]
    [item] = make_practice(conn, lesson["task"], NOW)

    with pytest.raises(Invalid, match="длиннее"):
        answer_practice(conn, item["id"], 1, "12" + " " * ANSWER_MAX + "5", TODAY)
    assert conn.execute("SELECT attempts FROM practice_item WHERE id = ?", (item["id"],)).fetchone()[0] == 0
    assert answer_practice(conn, item["id"], 1, "  12  ", TODAY) is True
    assert conn.execute("SELECT given FROM practice_item WHERE id = ?", (item["id"],)).fetchone()[0] == "12"


def test_the_page_named_in_the_task_goes_into_the_context(client, conn_factory, accounts):
    """«с. 14» подставляет страницу 14, а не главу целиком."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook
    from app.tutor.store import page_text_for

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        workbook = add_textbook(conn, subject, "Тетрадь", kind="workbook")
        conn.execute(
            "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, ?, ?, ?)",
            (workbook, 14, "Упражнение 5. Сложи числа.", "2026-09-15T08:00:00+00:00"),
        )
        conn.commit()

        assert page_text_for(conn, workbook, "с. 14 № 5") == "Упражнение 5. Сложи числа."
        assert page_text_for(conn, workbook, "упражнение 5") is None
        assert page_text_for(conn, workbook, None) is None


def test_exercises_are_taken_from_the_workbook_page():
    from app.tutor.store import exercises_near

    page = (
        "Упражнение 5. Сложи 2 и 3.\n"
        "Упражнение 6. Вычти 4 из 9.\n"
        "Упражнение 7. Умножь 3 на 3.\n"
    )

    assert exercises_near(page, after="5") == [
        "Упражнение 6. Вычти 4 из 9.",
        "Упражнение 7. Умножь 3 на 3.",
    ]


def test_an_exercise_without_a_reference_answer_is_not_checked(client, conn_factory, accounts):
    """«Сверить нечем» — уже принятое в проекте слово, а не «неверно».

    Ровно это отвечает разбор, когда solver не нашёл эталона (`NO_REFERENCE`);
    у упражнения из тетради случай тот же.
    """
    from app.tutor.store import NO_REFERENCE, answer_practice

    with conn_factory() as conn:
        conn.execute(
            "INSERT INTO task (child_id, source, text, created_at)"
            " VALUES (1, 'text', 'Задача', '2026-09-15T08:00:00+00:00')"
        )
        task_id = conn.execute("SELECT id FROM task ORDER BY id DESC LIMIT 1").fetchone()["id"]
        conn.execute(
            "INSERT INTO practice_item (task_id, statement, answer, difficulty, created_at)"
            " VALUES (?, 'Упражнение 6. Вычти 4 из 9.', '', 1, '2026-09-15T08:00:00+00:00')",
            (task_id,),
        )
        conn.commit()
        item = conn.execute(
            "SELECT id FROM practice_item ORDER BY id DESC LIMIT 1"
        ).fetchone()["id"]

        with pytest.raises(Invalid, match="сверить не с чем"):
            answer_practice(conn, item, 1, "12", date(2026, 9, 15))

        row = conn.execute("SELECT * FROM practice_item WHERE id = ?", (item,)).fetchone()

    assert row["correct"] is None, "неизвестный эталон не делает ответ неверным"
    assert NO_REFERENCE


# --- аудит 2026-09-16 -------------------------------------------------------


def test_a_finished_session_is_not_rewritten_by_a_repeat(lesson):
    """Повтор формы из старой вкладки переписывал проверенный результат.

    `finish` обновлял любую сессию: после верной сверки повтор «я застрял» менял
    `checked/solved` на `self_report/gave_up`, а повтор «решил сам» переносил
    дату завершения на другую неделю — вместе со статистикой, очками и
    семейной целью, без единого нового учебного действия.
    """
    from app.tutor.store import finish

    conn, session = lesson["conn"], lesson["session"]
    assert check_answer(conn, session, 1, "15", NOW) is True

    later = NOW + timedelta(days=7)
    finish(conn, session, 1, "gave_up", later, source="self_report")

    row = conn.execute(
        "SELECT outcome, outcome_source, ended_at FROM session WHERE id = ?", (session,)
    ).fetchone()
    assert row["outcome"] == "solved"
    assert row["outcome_source"] == "checked"
    assert row["ended_at"] == NOW.isoformat()


def test_parent_comment_preserves_a_checked_result(lesson):
    from app.tutor.motivation import standing
    from app.tutor.store import finish, reopen_with_parent

    conn, session = lesson["conn"], lesson["session"]
    finish(conn, session, 1, "solved", NOW, source="checked")
    before = standing(conn, 1, TODAY)
    reopen_with_parent(conn, session, 1, "Хорошо получилось", NOW)
    assert standing(conn, 1, TODAY) == before
    assert conn.execute(
        "SELECT outcome, outcome_source FROM session WHERE id = ?", (session,),
    ).fetchone()[:] == ("solved", "checked")
    assert conn.execute(
        "SELECT role FROM message WHERE session_id = ? ORDER BY id DESC LIMIT 1", (session,),
    ).fetchone()[0] == "parent"


def test_a_reopened_session_can_be_finished_again(lesson):
    """Идемпотентность не должна мешать взрослому вернуть разбор в работу."""
    from app.tutor.store import finish, reopen_with_parent

    conn, session = lesson["conn"], lesson["session"]
    finish(conn, session, 1, "gave_up", NOW, source="self_report")
    reopen_with_parent(conn, session, 1, "Смотри на знаменатель", NOW)
    finish(conn, session, 1, "solved", NOW, source="self_report")

    assert conn.execute(
        "SELECT outcome FROM session WHERE id = ?", (session,)
    ).fetchone()["outcome"] == "solved"


def test_a_parent_reply_reaches_the_model_as_an_adults_words(lesson, spy):
    """Реплика взрослого уходила модели как слова ребёнка.

    История отдаётся в запрос двумя ролями, и всё, что не от помощника, было
    «user» без пометки: объяснение родителя читалось как мысль самого ученика.
    """
    from app.tutor.store import reopen_with_parent

    conn, session = lesson["conn"], lesson["session"]
    reopen_with_parent(conn, session, 1, "Смотри на знаменатель", NOW)
    hint(conn, session, 1, NOW)

    said = [message["content"] for message in spy[-1]["messages"]]
    assert "Взрослый объяснил ребёнку: Смотри на знаменатель" in said
    assert "Смотри на знаменатель" not in said


def test_the_child_note_reaches_the_model_once(lesson, spy):
    """Реплика сохранялась, а потом читалась из истории И добавлялась отдельно.

    В запрос уходили две копии одного сообщения: лишний контекст и удвоенный
    вес последней реплики, до 1000 знаков на длинном сообщении.
    """
    conn, session = lesson["conn"], lesson["session"]
    hint(conn, session, 1, NOW, child_note="Я делил столбиком")

    sent = [
        message
        for message in spy[-1]["messages"]
        if message["content"] == "Я делил столбиком"
    ]
    assert len(sent) == 1
    said = [
        row
        for row in history(conn, session)
        if row["content"] == "Я делил столбиком"
    ]
    assert len(said) == 1


def test_a_worked_example_on_other_numbers_is_not_blocked():
    """Ступень 3 требует полностью разобранного примера, а страж его резал.

    «равно + число» отсекалось безусловно, и при эталоне 15 безопасное
    «2 + 3 равно 5» заменялось заглушкой: ступень «смотрим похожий пример» не
    могла состояться в принципе. Решение самой задачи при этом по-прежнему
    ловится — сравнением чисел, то есть более точным признаком.
    """
    example = "Смотри: 2 + 3 равно 5. Что здесь как у тебя?"
    assert guard.leaks_answer(example, "15", stage=3) is False
    assert guard.leaks_answer("Значит, получается 15.", "15", stage=3) is True
    # Без эталона проверять нечем — там слово рядом с числом остаётся признаком.
    assert guard.leaks_answer("Ответ: 5", None) is True


def test_the_giveaway_filter_survives_a_wrong_reference():
    """Исключение принадлежит ступени 3, а не любому непустому эталону.

    Прежде `_GIVEAWAY` выключался, как только у задачи появлялся эталон, — на
    всех пяти ступенях сразу. Код не знает, откуда взялось число в реплике, и
    эталон бывает неверным: solver, записавший для «2+2» ответ 5, пропускал
    на экран прямое «Ответ: 4».
    """
    assert guard.leaks_answer("Ответ: 4", "5", stage=1) is True
    assert guard.leaks_answer("Ответ: 4", "5", stage=5) is True
    # На ступени разбора примера это по-прежнему разрешено — и гарантией не
    # является: при ошибочном эталоне прямой ответ там пройдёт.
    assert guard.leaks_answer("Ответ: 4", "5", stage=3) is False
    # Эталон, названный прямо, ловится на любой ступени: сравнением чисел.
    assert guard.leaks_answer("Ответ: 5", "5", stage=3) is True


def test_a_book_from_another_subject_is_refused(client, conn_factory, accounts):
    """Списки формы независимы, а сервер проверял только принадлежность ребёнку.

    Задача по математике с тетрадью по русскому принималась, и в контекст
    модели уезжало место из книги чужого предмета.
    """
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook
    from app.tutor.store import agreeing_subject

    with conn_factory() as conn:
        maths = add_subject(conn, 1, "Математика", 2026)
        russian = add_subject(conn, 1, "Русский язык", 2026)
        workbook = add_textbook(conn, russian, "Тетрадь по русскому", kind="workbook")

        with pytest.raises(Invalid):
            agreeing_subject(conn, 1, maths, workbook)

        # Книга без предмета сама его и задаёт: прежде правило не подставлялось.
        assert agreeing_subject(conn, 1, None, workbook)[0] == russian


def test_an_ambiguous_current_chapter_is_not_guessed(client, conn_factory, accounts):
    """При двух отмеченных главах бралась произвольная первая — чужая тема."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_chapter, add_textbook, set_current_chapter
    from app.tutor.store import chapter_for_context

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        first = add_textbook(conn, subject, "Учебник А")
        second = add_textbook(conn, subject, "Учебник Б")
        one = add_chapter(conn, first, "Дроби")
        two = add_chapter(conn, second, "Проценты")
        set_current_chapter(conn, first, one)
        set_current_chapter(conn, second, two)

        assert chapter_for_context(conn, subject, None) is None
        # А с названной книгой неоднозначности нет.
        book = conn.execute("SELECT * FROM textbook WHERE id = ?", (second,)).fetchone()
        assert chapter_for_context(conn, subject, book) == two


def test_topic_score_does_not_depend_on_the_order_of_answers(client, conn_factory, accounts):
    """Итог подхода к теме — доля верных, а не порядок ответов.

    Прежде первая ошибка ставила сегодняшнюю дату, и последующие успехи серию
    уже не растили: один и тот же набор ответов давал разный итог в
    зависимости от того, с чего ребёнок начал.
    """
    from app.tutor.store import ensure_topic, update_mastery

    def score(order):
        with conn_factory() as conn:
            topic = ensure_topic(conn, None, None) or _topic(conn)
            for correct in order:
                update_mastery(conn, 1, topic, correct=correct, today=TODAY)
            row = conn.execute(
                "SELECT streak, level FROM mastery WHERE topic_id = ?", (topic,)
            ).fetchone()
            conn.execute("DELETE FROM mastery")
            conn.commit()
            return row["streak"], row["level"]

    def _topic(conn):
        from app.profile.store import add_subject

        return ensure_topic(conn, add_subject(conn, 1, "Математика", 2026), None)

    assert score([True, True, False]) == score([False, True, True])
    assert score([True, False, True]) == score([True, True, False])


def test_a_long_test_does_not_punish_more_than_a_short_one(client, conn_factory, accounts):
    """Пять промахов снимали несколько ступеней, один — одну.

    Число вопросов не измеряет, насколько ребёнок освоил тему: шаг назад один
    в любом случае.
    """
    from app.profile.store import add_subject
    from app.tutor.store import ensure_topic, update_mastery

    with conn_factory() as conn:
        topic = ensure_topic(conn, add_subject(conn, 1, "Математика", 2026), None)
        # Три успешных дня подряд — серия 3.
        for shift in range(3):
            update_mastery(conn, 1, topic, correct=True, today=TODAY + timedelta(days=shift))
        assert conn.execute(
            "SELECT streak FROM mastery WHERE topic_id = ?", (topic,)
        ).fetchone()["streak"] == 3

        later = TODAY + timedelta(days=10)
        for _ in range(5):
            update_mastery(conn, 1, topic, correct=False, today=later)

        assert conn.execute(
            "SELECT streak FROM mastery WHERE topic_id = ?", (topic,)
        ).fetchone()["streak"] == 2, "подход — один шаг назад, а не пять"


# --- находки авто-ревью 2026-09-19 ------------------------------------------


def test_a_silent_model_does_not_advance_the_ladder(lesson, monkeypatch):
    """Сбой транспорта не проматывает ступень: подсказки не было.

    Прежде «ещё подсказка» двигала ступень до вызова модели и сохраняла её даже
    тогда, когда модель молчала. Ребёнок видел сообщение об ошибке, а лестница
    уже стояла дальше: следующее нажатие давало подсказку ступени через одну, и
    та, которую он просил, не показывалась никогда.
    """
    conn, session = lesson["conn"], lesson["session"]

    def broken(*args, **kwargs):
        raise LLMUnavailable("помощник сейчас не отвечает")

    monkeypatch.setattr("app.tutor.store.ask", broken)

    turn = hint(conn, session, 1, NOW, advance=True)

    assert turn.stage == 1, "ступень та же, что была"
    assert conn.execute(
        "SELECT stage FROM session WHERE id = ?", (session,)
    ).fetchone()[0] == 1


# --- находки авто-ревью 2026-09-26 ------------------------------------------


def test_the_childs_note_keeps_the_stage_it_was_written_on(lesson, monkeypatch):
    """Реплика ребёнка писалась со СЛЕДУЮЩЕЙ ступенью ещё до вызова модели.

    Модель молчит — разбор остаётся на прежней ступени, а реплика в истории
    числилась на следующей, где разбор так и не побывал.
    """
    conn, session = lesson["conn"], lesson["session"]

    def broken(*args, **kwargs):
        raise LLMUnavailable("помощник сейчас не отвечает")

    monkeypatch.setattr("app.tutor.store.ask", broken)

    hint(conn, session, 1, NOW, child_note="Не понял, что делить", advance=True)

    assert conn.execute(
        "SELECT stage FROM message WHERE session_id = ? AND content = ?",
        (session, "Не понял, что делить"),
    ).fetchone()[0] == 1


def test_references_for_workbook_exercises_are_found_outside_a_transaction(
    client, conn_factory, accounts, monkeypatch
):
    """Модель не вызывается под открытой блокировкой записи.

    Эталоны к заданиям со страницы тетради добывал `solve_statement` прямо между
    вставками: сетевой вызов до полутора минут держал блокировку записи SQLite,
    и пишущие запросы других детей и родителя ждали её минутами. Заодно та
    «транзакция» всё равно не была атомарной — `ask` пишет расход и коммитит.
    """
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook
    from app.tutor.store import add_task

    inside = []

    def fake_ask(conn, role, messages, **kwargs):
        inside.append(conn.in_transaction)
        return Reply("7", "gemma4:12b", 1, 1, 0.0)

    monkeypatch.setattr("app.tutor.store.ask", fake_ask)

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        workbook = add_textbook(conn, subject, "Тетрадь", kind="workbook")
        conn.execute(
            "INSERT INTO book_page (textbook_id, number, text, read_at) VALUES (?, ?, ?, ?)",
            (
                workbook,
                14,
                "Упражнение 5. Сложи 2 и 3.\n"
                "Упражнение 6. Вычти 4 из 9.\n"
                "Упражнение 7. Умножь 3 на 3.\n",
                "2026-09-15T08:00:00+00:00",
            ),
        )
        conn.commit()
        task_id = add_task(
            conn, 1, "Упражнение 5", NOW, subject_id=subject, book_id=workbook,
            place="с. 14 № 5",
        )

        items = make_practice(conn, task_id, NOW)

    assert [item["statement"] for item in items] == [
        "Упражнение 6. Вычти 4 из 9.",
        "Упражнение 7. Умножь 3 на 3.",
    ]
    assert inside and not any(inside), "модель зовут вне транзакции"
    assert all(item["answer"] == "7" for item in items), "эталон всё так же записан"


def test_a_solve_confirmed_by_the_adult_is_not_the_childs_self_report(
    client, conn_factory, accounts
):
    """«Отмечено самим» — только кнопка ребёнка «я решил сам».

    Счётчик считался как «всё, что не `checked`», и в него попадали и решение,
    подтверждённое взрослым, и отсутствующий источник: за родительскую отметку
    начислялись очки самоотчёта, а экран подписывал её самоотчётом ребёнка.
    """
    from datetime import timedelta

    from app.tutor.motivation import POINTS_PER_SELF_REPORT, POINTS_PER_SOLVED, standing
    from app.tutor.store import add_task, finish, start_session

    with conn_factory() as conn:
        for number, source in enumerate(("checked", "self_report", "parent"), start=1):
            task_id = add_task(conn, 1, f"Задача {number}", NOW, answer="15")
            session_id = start_session(conn, 1, task_id, NOW)
            finish(conn, session_id, 1, "solved", NOW, source=source)

        result = standing(conn, 1, TODAY)
        next_week = NOW + timedelta(days=7)
        future = add_task(conn, 1, "Задача на следующей неделе", next_week, answer="15")
        future_session = start_session(conn, 1, future, next_week)
        finish(conn, future_session, 1, "solved", next_week, source="checked")
        assert standing(conn, 1, TODAY).family_done == 2

    assert (result.solved, result.self_reported) == (1, 1)
    assert result.points == POINTS_PER_SOLVED + POINTS_PER_SELF_REPORT
