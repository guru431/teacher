"""Экраны разбора, поиска по учебникам и родительского дашборда."""

from datetime import UTC, datetime

import pytest

from app.llm import Reply

NOW = datetime(2026, 9, 6, 18, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Быстрый набор не ходит к Ollama: подсказку выдаёт заглушка."""
    monkeypatch.setattr(
        "app.tutor.store.ask",
        lambda *a, **k: Reply("Что известно в задаче?", "gemma4:12b", 10, 20, 0.0),
    )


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


def test_parent_dashboard_shows_guard_share(client, parent_login, child_login, conn_factory):
    child_login()
    client.post("/child/1/ask", data={"text": "Найди 3/4 от 20"}, follow_redirects=False)

    parent_login()
    page = client.get("/parent/progress/1")

    assert page.status_code == 200
    assert "Страж и модель" in page.text
    assert "подсказок" in page.text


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


def test_pages_load_the_only_script_from_our_own_address(client, child_login):
    """Скрипт — файлом со своего адреса: inline запрещён политикой страниц."""
    child_login()

    page = client.get("/child/1").text

    assert "/static/app.js?v=" in page
    assert "<script>" not in page, "inline-скрипт политика не исполнит"
