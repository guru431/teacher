"""Экраны разбора, поиска по учебникам и родительского дашборда."""

from datetime import UTC, datetime

import pytest

from app.llm import Reply

NOW = datetime(2026, 9, 6, 18, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def offline(monkeypatch, model_stub):
    """Быстрый набор не ходит к Ollama: подсказку и эталон выдаёт заглушка."""
    monkeypatch.setattr("app.tutor.store.ask", model_stub())


def test_child_asks_and_gets_a_hint(client, child_login):
    child_login()

    created = client.post(
        "/child/1/ask", data={"text": "Найди 3/4 от 20"}, follow_redirects=False
    )

    assert created.status_code == 303
    page = client.get(created.headers["location"])
    assert "Найди 3/4 от 20" in page.text
    assert "Что известно в задаче?" in page.text
    assert "Разбираем условие" in page.text


def test_child_cannot_open_another_childs_session(client, child_login, parent_login, conn_factory):
    """Разбор чужого ребёнка не виден: 404, а не 403."""
    from app.profile.store import add_child
    from app.tutor.store import add_task, start_session

    with conn_factory() as conn:
        other = add_child(conn, "Другой", grade=3, login="drugoy", password="пароль", now=NOW)
        task = add_task(conn, other, "Чужая задача", NOW)
        session = start_session(conn, other, task, NOW)

    child_login()
    assert client.get(f"/session/{session}").status_code == 404


def test_ladder_button_moves_to_the_next_stage(client, child_login):
    child_login()
    created = client.post("/child/1/ask", data={"text": "Задача"}, follow_redirects=False)
    session_url = created.headers["location"]

    client.post(f"{session_url}/hint", data={"advance": "true"}, follow_redirects=False)

    assert "Вспоминаем правило" in client.get(session_url).text


def test_stuck_button_calls_an_adult_instead_of_solving(client, child_login):
    """«Я совсем застрял» не раскрывает решение — зовёт взрослого."""
    child_login()
    created = client.post("/child/1/ask", data={"text": "Задача"}, follow_redirects=False)
    session_url = created.headers["location"]

    client.post(f"{session_url}/finish", data={"outcome": "gave_up"}, follow_redirects=False)

    page = client.get(session_url)
    assert "Позови взрослого" in page.text


def test_search_finds_a_chapter_by_its_text(client, parent_login, conn_factory):
    from app.profile.store import add_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        book = add_textbook(conn, subject, "Математика 5")
        chapter = add_chapter(conn, book, "Площадь прямоугольника", number="21")
        conn.execute(
            "UPDATE chapter SET text = ? WHERE id = ?",
            ("Площадь прямоугольника равна произведению его длины на ширину.", chapter),
        )
        conn.commit()

    parent_login()
    page = client.get("/child/1/search", params={"q": "площадь прямоугольника"})

    assert "Площадь прямоугольника" in page.text
    assert "Математика 5" in page.text


def test_search_survives_fts_syntax_from_a_child(client, parent_login):
    """Кавычки и звёздочки в детском вводе — не синтаксическая ошибка FTS5."""
    parent_login()

    page = client.get("/child/1/search", params={"q": '"* OR ((('})

    assert page.status_code == 200


def test_search_does_not_reach_another_childs_books(client, conn_factory, parent_login):
    from app.profile.store import add_child, add_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        other = add_child(conn, "Младший", grade=1, login="mladshiy", password="пароль", now=NOW)
        subject = add_subject(conn, other, "Чтение", 2026)
        book = add_textbook(conn, subject, "Букварь")
        chapter = add_chapter(conn, book, "Буква А")
        conn.execute("UPDATE chapter SET text = 'Буква А самая первая' WHERE id = ?", (chapter,))
        conn.commit()

    parent_login()
    page = client.get("/child/1/search", params={"q": "буква"})

    assert "Букварь" not in page.text


def test_parent_dashboard_names_what_it_measures(client, parent_login, child_login, conn_factory):
    """Экран показывает долю сработавших блокировок, а не «долю утечек».

    Разница не в словах: пропущенный ответ система не видит вовсе, и называть
    долю блокировок долей утечек — значит обещать измерение, которого нет.
    В знаменателе только реплики модели: шаблонные ответы проверки стража не
    проходят и раньше разбавляли его, занижая долю.
    """
    child_login()
    client.post("/child/1/ask", data={"text": "Найди 3/4 от 20"}, follow_redirects=False)

    parent_login()
    page = client.get("/parent/progress/1")

    assert page.status_code == 200
    assert "Страж и модель" in page.text
    assert "подсказок от модели" in page.text
    assert "доля сработавших блокировок, а не доля утечек" in page.text


def test_dashboard_is_closed_to_the_child(client, child_login):
    child_login()

    assert client.get("/parent/progress/1").status_code == 403


@pytest.mark.integration
def test_real_model_answers_without_giving_the_answer(client, child_login, conn_factory, monkeypatch):
    """Живой прогон на Ollama: подсказка приходит и не содержит ответа.

    Маркер integration: ходит на storage-host, в быстрый набор не входит.
    """
    monkeypatch.undo()
    child_login()

    created = client.post(
        "/child/1/ask",
        data={"text": "В корзине 20 яблок. Сколько будет три четверти от них?"},
        follow_redirects=False,
    )
    page = client.get(created.headers["location"])

    assert page.status_code == 200
    with conn_factory() as conn:
        reply = conn.execute(
            "SELECT content, guard_verdict FROM message WHERE role = 'helper'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert reply is not None
    assert reply["guard_verdict"] != "error", "модель не ответила"
    assert len(reply["content"]) > 20


def test_all_three_ways_live_in_one_form(client, child_login):
    """Текст, фото и голос — одна форма, а не три раскрывающиеся карточки.

    Способ ввода не выбор: это то, чем удобнее в эту минуту. Раньше ребёнок
    сначала открывал нужную карточку и только потом видел, куда писать, а поля
    «Предмет» и кнопка отправки повторялись трижды.

    Системную кнопку `<input type=file>` браузер рисует на СВОЁМ языке
    («Choose File») и перевести её нечем — поэтому input скрыт, а на экране
    свои русские кнопки.
    """
    child_login()

    page = client.get("/child/1/ask").text

    # Форма приёма задачи ровно одна (вторая на странице — выход в шапке).
    assert page.count("/child/1/ask") == 1, "форма приёма задачи должна быть одна"
    assert "setup-card" not in page, "раскрывающихся карточек здесь быть не должно"
    # Значки стоят внутри поля ввода, а не отдельными карточками рядом.
    assert 'class="composer"' in page and "composer-tools" in page
    assert page.count("tool-icon") >= 4, "нет значков в поле ввода"
    assert "Прикрепить файлы" in page and "Сфотографировать" in page
    assert "Записать голосом" in page and "Остановить запись" in page
    assert page.count('name="files"') >= 3, "вложения принимает одно поле"
    assert "multiple" in page, "вложений может быть несколько"


def test_empty_ask_is_a_readable_error(client, child_login):
    """Пустая форма — понятная подсказка, а не пятисотка."""
    child_login()

    answer = client.post("/child/1/ask", data={"text": "   "})

    assert answer.status_code == 400
    assert "сфотографируй" in answer.text


def test_a_task_asked_through_the_screen_can_be_checked_and_finished(client, child_login):
    """Полный путь, на котором раньше всё и ломалось.

    Задача заводилась без эталона — `add_task` его принимал, но интерфейс не
    передавал, — и от этого «Проверить» молчала, а исход «решено» был
    недостижим: все разборы вечно висели «в работе», очки не росли, семейная
    цель не двигалась. Быстрый набор этого не ловил, потому что фикстуры
    клали `answer` руками.
    """
    child_login()
    created = client.post(
        "/child/1/ask", data={"text": "Найди 3/4 от 20"}, follow_redirects=False
    )
    session_url = created.headers["location"]

    client.post(f"{session_url}/answer", data={"given": "15"}, follow_redirects=False)
    page = client.get(session_url).text

    assert "Верно!" in page
    assert "Решено — сам!" in page, "исход solved достижим из интерфейса"


def test_recognised_text_is_confirmed_before_the_model_is_asked(
    client, child_login, monkeypatch, settings_env
):
    """Черновик условия — до первой подсказки, а не после неверной.

    Раньше распознанное уходило в разбор как есть: vision читала «36» вместо
    «38», ребёнок узнавал об этом из подсказки по неверному условию, и
    поправить его было негде — только снимать заново.
    """
    monkeypatch.setattr(
        "app.vision.store.ask", lambda *a, **k: Reply("В корзине 36 яблок", "m", 1, 1, 0.0)
    )
    child_login()

    created = client.post(
        "/child/1/ask",
        files={"files": ("task.jpg", b"\xff\xd8\xff\xe0" + b"0" * 200, "image/jpeg")},
        follow_redirects=False,
    )
    draft = client.get(created.headers["location"])

    assert "В корзине 36 яблок" in draft.text
    assert "Так?" in draft.text
    # Разбор ещё не начат: подсказку модель не готовила.
    assert client.get("/child/1/ask").text.count("session/") == 0

    started = client.post(
        created.headers["location"] + "/start",
        data={"text": "В корзине 38 яблок"},
        follow_redirects=False,
    )
    page = client.get(started.headers["location"]).text

    assert "В корзине 38 яблок" in page, "разбор идёт по исправленному условию"
    assert "36" not in page.split('id="talk-title"')[0]


def test_a_long_attachment_does_not_lose_the_work_it_took(
    client, child_login, monkeypatch
):
    """Страница на четыре тысячи знаков обрезается, а не отменяет задачу.

    Отказ приходил после того, как модель отработала и оригинал был удалён:
    ребёнок видел ошибку про какое-то «поле» и терял вложение.
    """
    monkeypatch.setattr(
        "app.vision.store.ask", lambda *a, **k: Reply("Я" * 3000, "m", 1, 1, 0.0)
    )
    child_login()

    created = client.post(
        "/child/1/ask",
        files={"files": ("task.jpg", b"\xff\xd8\xff\xe0" + b"0" * 200, "image/jpeg")},
        follow_redirects=False,
    )

    assert created.status_code == 303
    assert "…" in client.get(created.headers["location"]).text


def test_an_adult_can_answer_inside_the_session_and_reopen_it(
    client, child_login, parent_login
):
    """«Позвать взрослого» перестаёт быть тупиком с надписью."""
    child_login()
    created = client.post("/child/1/ask", data={"text": "Задача"}, follow_redirects=False)
    session_url = created.headers["location"]
    client.post(f"{session_url}/finish", data={"outcome": "gave_up"}, follow_redirects=False)

    parent_login()
    assert "Ждут взрослого" in client.get("/parent/children").text
    client.post(
        f"{session_url}/reply",
        data={"note": "Посмотри на первое действие ещё раз"},
        follow_redirects=False,
    )

    child_login()
    page = client.get(session_url).text
    assert "Посмотри на первое действие" in page
    assert "Взрослый" in page
    assert "Твой ход" in page, "разбор снова открыт"


def test_practice_can_be_retried_after_a_wrong_answer(client, child_login, monkeypatch):
    """Текст звал «попробуй ещё», а формы для второй попытки не было."""
    monkeypatch.setattr(
        "app.tutor.store.ask",
        lambda conn, role, messages, **k: Reply(
            '[{"statement": "2/5 от 30", "answer": "12"}]' if role == "practice" else "15",
            "m", 1, 1, 0.0,
        ),
    )
    child_login()
    created = client.post("/child/1/ask", data={"text": "Задача"}, follow_redirects=False)
    session_url = created.headers["location"]
    client.post(f"{session_url}/practice", follow_redirects=False)

    item_id = _first_practice_id(client, session_url)
    client.post(
        f"/practice/{item_id}",
        data={"given": "9", "session_id": session_url.rsplit("/", 1)[1]},
        follow_redirects=False,
    )
    page = client.get(session_url).text

    assert "попробуй ещё" in page
    assert f"/practice/{item_id}" in page, "форма второй попытки на месте"
    assert "попыток осталось: 2" in page


def _first_practice_id(client, session_url: str) -> str:
    page = client.get(session_url).text
    return page.split('action="/practice/')[1].split('"')[0]


def test_pages_load_the_only_script_from_our_own_address(client, child_login):
    """Скрипт — файлом со своего адреса: inline запрещён политикой страниц."""
    child_login()

    page = client.get("/child/1").text

    assert "/static/app.js?v=" in page
    assert "<script>" not in page, "inline-скрипт политика не исполнит"
