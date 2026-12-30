"""Экраны разбора, поиска по учебникам и родительского дашборда."""

from datetime import UTC, datetime
import re

import pytest

from app.llm import Reply
from tests.conftest import gateway_key

NOW = datetime(2026, 9, 6, 18, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def offline(monkeypatch, model_stub):
    """Быстрый набор не ходит в шлюз: подсказку и эталон выдаёт заглушка."""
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
    assert dict(page.context["usage"]) == {"calls": 0, "tokens": 0, "cost": 0}


def test_dashboard_starts_with_the_topics_that_struggle(client, parent_login, conn_factory):
    """«Где буксует» открывался выученными темами.

    Сортировка шла по названию уровня, а по алфавиту `known` стоит раньше
    `shaky` и `unknown`: то, ради чего родитель открывает блок, уезжало вниз.
    """
    from datetime import date, timedelta

    from app.profile.store import add_subject
    from app.tutor.store import update_mastery

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        learnt, stuck = (
            conn.execute(
                "INSERT INTO topic (subject_id, name) VALUES (?, ?) RETURNING id",
                (subject, name),
            ).fetchone()[0]
            for name in ("Тема выученная", "Тема трудная")
        )
        conn.commit()
        for day in range(3):
            update_mastery(
                conn, 1, learnt, correct=True, today=date(2026, 9, 1) + timedelta(days=day)
            )
        update_mastery(conn, 1, stuck, correct=False, today=date(2026, 9, 3))

    parent_login()
    page = client.get("/parent/progress/1").text

    assert page.index("Тема трудная") < page.index("Тема выученная")


def test_dashboard_limits_topics_and_keeps_the_struggling_one_first(
    client, parent_login, conn_factory
):
    from datetime import date

    from app.profile.store import add_subject
    from app.tutor.store import record_mastery

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        for number in range(23):
            topic = conn.execute(
                "INSERT INTO topic (subject_id, name) VALUES (?, ?)",
                (subject, f"Тема {number:02d}"),
            ).lastrowid
            record_mastery(conn, 1, topic, correct=number < 22, today=date(2026, 9, 3))
        conn.commit()

    parent_login()
    response = client.get("/parent/progress/1")
    assert response.status_code == 200
    topics = response.context["shaky"]
    assert len(topics) == 20
    assert topics[0]["topic_name"] == "Тема 22"
    assert "Тема 21" not in response.text


def test_dashboard_is_closed_to_the_child(client, child_login):
    child_login()

    assert client.get("/parent/progress/1").status_code == 403


@pytest.mark.integration
def test_real_model_answers_without_giving_the_answer(client, child_login, conn_factory, monkeypatch):
    """Живой прогон через шлюз: подсказка приходит и не содержит ответа.

    Маркер integration: ходит в шлюз на локальный сервер, в быстрый набор не входит.
    """
    monkeypatch.undo()
    key = gateway_key()
    if not key:
        pytest.skip("нет GATEWAY_KEY_TEACHER ни в окружении, ни в vault")
    monkeypatch.setenv("GATEWAY_KEY_TEACHER", key)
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

    # Форма приёма задачи ровно одна. Считается именно `action`: ссылка на тот
    # же адрес есть теперь и в постоянном меню ребёнка.
    assert page.count('action="/child/1/ask"') == 1, "форма приёма задачи должна быть одна"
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
        data={"text": "В корзине 38 яблок",
              "instance_key": re.search(r'name="instance_key" value="([^"]+)"', draft.text)[1]},
        follow_redirects=False,
    )
    page = client.get(started.headers["location"]).text

    assert "В корзине 38 яблок" in page, "разбор идёт по исправленному условию"
    # Ищется условие, а не голое «36»: в шапке стоит хеш статики (`?v=…`), и
    # после правки app.js он сам содержал «36».
    assert "36 яблок" not in page.split('id="talk-title"')[0]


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
    assert "Рассказать помощнику" in page, "разбор снова открыт"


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


def test_a_recognised_draft_survives_a_closed_tab(client, child_login, conn_factory, monkeypatch):
    """Разбора у черновика нет, поэтому история его не показывала.

    Ребёнок закрывал экран подтверждения — и повторная загрузка того же снимка
    заставляла ещё раз ждать распознавание, плодя незавершённые задачи.
    """
    monkeypatch.setattr(
        "app.vision.store.ask",
        lambda *a, **k: Reply("В корзине 24 яблока. Сколько это?", "m", 5, 5, 0.0),
    )
    child_login()
    client.post(
        "/child/1/ask",
        files={"files": ("task.jpg", b"\xff\xd8\xff\xe0" + b"0" * 200, "image/jpeg")},
        follow_redirects=False,
    )

    page = client.get("/child/1/ask")
    assert "Прочитано, но не разобрано" in page.text
    assert "В корзине 24 яблока" in page.text

    with conn_factory() as conn:
        draft = conn.execute("SELECT id, instance_key FROM task WHERE status = 'draft'").fetchone()
    data = {"instance_key": draft["instance_key"]}
    dropped = client.post(f"/task/{draft['id']}/drop", data=data, follow_redirects=False)

    assert dropped.status_code == 303
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 0


def test_confirming_the_same_draft_twice_gives_one_session(client, child_login, conn_factory, monkeypatch):
    """Распознавание идёт до полутора минут — ответ формы успевает оборваться.

    Повторное нажатие приходило на ту же задачу, а проверка «сессии ещё нет» и
    вставка расходились между собой.
    """
    monkeypatch.setattr(
        "app.vision.store.ask",
        lambda *a, **k: Reply("В корзине 24 яблока. Сколько это?", "m", 5, 5, 0.0),
    )
    child_login()
    client.post(
        "/child/1/ask",
        files={"files": ("task.jpg", b"\xff\xd8\xff\xe0" + b"0" * 200, "image/jpeg")},
        follow_redirects=False,
    )
    with conn_factory() as conn:
        draft = conn.execute("SELECT id, instance_key FROM task WHERE status = 'draft'").fetchone()

    for _ in range(2):
        started = client.post(
            f"/task/{draft['id']}/start", data={"text": "Условие", "instance_key": draft["instance_key"]},
            follow_redirects=False,
        )
        assert started.status_code == 303
    stale = client.post(
        f"/task/{draft['id']}/drop", data={"instance_key": draft["instance_key"]}, follow_redirects=False,
    )
    assert stale.status_code == 409

    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM session").fetchone()[0] == 1


def test_task_is_published_only_with_its_attachment_rows(client, child_login, conn_factory, monkeypatch):
    from app.tutor.store import drafts_of
    from app.vision.store import add_attachment

    def observe(*args, **kwargs):
        with conn_factory() as other:
            assert drafts_of(other, 1) == []
        return add_attachment(*args, **kwargs)

    monkeypatch.setattr("app.web.routes_tutor.add_attachment", observe)
    child_login()
    result = client.post(
        "/child/1/ask", files={"files": ("test.txt", b"2+2", "text/plain")}, follow_redirects=False,
    )
    assert result.status_code == 303
    with conn_factory() as conn:
        assert len(drafts_of(conn, 1)) == conn.execute("SELECT COUNT(*) FROM attachment").fetchone()[0] == 1


def test_history_source_survives_year_change_and_must_match_book(client, child_login, conn_factory):
    from app.profile.store import add_subject, set_active_year
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        old = add_subject(conn, 1, "Математика", 2025)
        add_subject(conn, 1, "Математика", 2026)
        set_active_year(conn, 1, 2026)
        book = add_textbook(conn, old, "Программа пятого класса")
        chapter = add_chapter(conn, book, "Дроби")
        other_book = add_textbook(conn, old, "Другая книга")
    child_login()
    page = client.get(f"/child/1/ask?book_id={book}&chapter_id={chapter}").text
    assert ">Математика · 2025<" in page and "Из главы «Дроби»" in page
    bad = client.post("/child/1/ask", data={
        "subject_id": old, "book_id": other_book, "chapter_id": chapter, "text": "Реши задачу",
    })
    assert bad.status_code == 400
    result = client.post("/child/1/ask", data={
        "subject_id": old, "book_id": book, "chapter_id": chapter, "text": "Реши задачу",
    }, follow_redirects=False)
    assert result.status_code == 303
    with conn_factory() as conn:
        assert tuple(conn.execute("SELECT subject_id, book_id, chapter_id FROM task").fetchone()) == (old, book, chapter)


def test_a_parent_answer_is_marked_new_until_the_child_opens_it(
    client, child_login, parent_login, conn_factory
):
    """Взрослый отвечает позже, когда ребёнок уже закрыл разбор.

    Без отдельного признака ответ обнаруживался только при повторном открытии
    истории — и родитель не знал, вернулся ли ребёнок к объяснению.
    """
    child_login()
    created = client.post(
        "/child/1/ask", data={"text": "Найди 3/4 от 20"}, follow_redirects=False
    )
    session = created.headers["location"].rsplit("/", 1)[-1]
    client.post(f"/session/{session}/finish", data={"outcome": "gave_up"}, follow_redirects=False)

    parent_login()
    client.post(f"/session/{session}/reply", data={"note": "Посмотри первое действие"})

    child_login()
    assert "Взрослый ответил" in client.get("/child/1").text

    client.get(f"/session/{session}")
    assert "Взрослый ответил" not in client.get("/child/1").text


def test_the_card_collects_what_to_do_today(client, child_login, conn_factory):
    """Сроки домашки, метки «принести» и темы лежали по разным экранам."""
    from app.profile.store import add_subject
    from app.tutor.homework import add_homework

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        add_homework(conn, 1, subject, "2026-01-10", "Упражнение 45", NOW)

    child_login()
    page = client.get("/child/1").text

    assert "Что сделать сегодня" in page
    assert "Упражнение 45" in page
    assert "просрочено" in page, "невыполненное вчера — не «мимо»"


def test_a_search_result_opens_the_chapter_itself(client, child_login, conn_factory):
    """Поиск находил главу, но открыть её было негде.

    Ребёнку приходилось запоминать название и искать книгу заново, а у книги
    без PDF прочитать текст главы было нельзя вовсе.
    """
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", 2026), "Математика 5")
        chapter = conn.execute(
            "INSERT INTO chapter (textbook_id, number, title, text)"
            " VALUES (?, '4', 'Площадь прямоугольника', 'Площадь равна произведению сторон.')"
            " RETURNING id",
            (book,),
        ).fetchone()[0]
        conn.commit()

    child_login()
    found = client.get("/child/1/search", params={"q": "площадь"})
    assert f"/child/1/chapter/{chapter}" in found.text

    page = client.get(f"/child/1/chapter/{chapter}")
    assert page.status_code == 200
    assert "Площадь равна произведению сторон" in page.text


def test_someone_elses_chapter_is_absent_not_forbidden(client, child_login, conn_factory):
    from app.profile.store import add_child, add_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        other = add_child(conn, "Другой", grade=3, login="drug2", password="пароль", now=NOW)
        book = add_textbook(conn, add_subject(conn, other, "Чтение", 2026), "Букварь")
        theirs = add_chapter(conn, book, "Буква А")

    child_login()

    assert client.get(f"/child/1/chapter/{theirs}").status_code == 404


def test_last_years_subjects_leave_the_working_lists(client, parent_login, child_login, conn_factory):
    """Переход заводил новые предметы, а `list_subjects` выбирал все годы.

    В каждой форме стояли две «Математики» без года в подписи — выбрать нужную
    было невозможно.
    """
    from app.profile.store import add_subject, set_active_year

    with conn_factory() as conn:
        add_subject(conn, 1, "Математика", 2026)
        add_subject(conn, 1, "Математика", 2027)
        # Год переключён явно — так же, как это делает переход на новый год.
        set_active_year(conn, 1, 2027)

    child_login()
    page = client.get("/child/1/ask").text
    assert page.count(">Математика · 2027<") == 1
    assert ">Математика · 2026<" not in page
    # В настройках видны обе — там и история, и удаление прошлогодней записи.
    parent_login()
    setup = client.get("/parent/child/1").text
    assert "прошлый год" in setup


def test_a_future_subject_does_not_switch_the_working_year(
    client, parent_login, child_login, conn_factory
):
    """Предмет будущего года не должен подменять действующую программу.

    Год считался как `MAX(subject.year)`, и заведённая заранее биология 2027-го
    — или опечатка в правке одного предмета — оставляла в рабочих списках её
    одну: ни перехода через «Новый учебный год», ни выбора родителя не было.
    """
    from app.profile.store import add_subject, set_active_year

    with conn_factory() as conn:
        add_subject(conn, 1, "Математика", 2026)
        add_subject(conn, 1, "Русский язык", 2026)
        add_subject(conn, 1, "Биология", 2027)

    child_login()
    ask = client.get("/child/1/ask").text
    assert ">Математика · 2026<" in ask and ">Русский язык · 2026<" in ask
    assert ">Биология · 2027<" not in ask, "будущий предмет не вытесняет действующие"
    parent_login()
    assert "будущий год" in client.get("/parent/child/1").text
    child_login()

    # А явный переход — переключает, и тогда в списках остаётся новый год.
    with conn_factory() as conn:
        set_active_year(conn, 1, 2027)
    ask = client.get("/child/1/ask").text
    assert ">Биология · 2027<" in ask and ">Математика · 2026<" not in ask


def test_switching_to_an_empty_year_is_refused(client, parent_login, conn_factory):
    """Пустой год — ровно то состояние, из-за которого списки пустели."""
    from app.errors import Invalid
    from app.profile.store import add_subject, set_active_year

    import pytest as _pytest

    with conn_factory() as conn:
        add_subject(conn, 1, "Математика", 2026)
        with _pytest.raises(Invalid):
            set_active_year(conn, 1, 2030)


def test_a_task_remembers_the_book_and_the_place(client, child_login, conn_factory):
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        workbook = add_textbook(conn, subject, "Тетрадь", kind="workbook")

    child_login()

    client.post(
        "/child/1/ask",
        data={
            "text": "Сложи 2 и 3",
            "subject_id": str(subject),
            "book_id": str(workbook),
            "place": "с. 14 № 5",
        },
        follow_redirects=False,
    )

    with conn_factory() as conn:
        task = conn.execute("SELECT * FROM task ORDER BY id DESC LIMIT 1").fetchone()
    assert task["book_id"] == workbook
    assert task["place"] == "с. 14 № 5"


def test_a_book_of_another_child_is_refused_before_the_model(
    client, child_login, conn_factory, monkeypatch
):
    """Проверка принадлежности идёт до чтения файлов и до вызова модели."""
    from app.profile.store import add_child, add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        other = add_child(
            conn, "Младший", grade=1, login="doch", password="пароль-дочери", now=NOW
        )
        stranger = add_subject(conn, other, "Чтение", year=2026)
        alien = add_textbook(conn, stranger, "Чужая тетрадь", kind="workbook")

    def explode(*args, **kwargs):
        raise AssertionError("модель не должна вызываться на чужой книге")

    monkeypatch.setattr("app.tutor.store.ask", explode)
    child_login()

    answer = client.post(
        "/child/1/ask",
        data={"text": "Сложи 2 и 3", "subject_id": str(subject), "book_id": str(alien)},
    )

    assert answer.status_code == 404


def test_old_sessions_stay_reachable(client, child_login, conn_factory, model_stub, monkeypatch):
    """Короткие списки обрывались насовсем — без пагинации и «показать ещё».

    Незаконченный разбор недельной давности выпадал из навигации, как только
    появлялись новые: открыть его можно было, только угадав номер в адресе.
    """
    from app.tutor.store import add_task, start_session

    monkeypatch.setattr("app.tutor.store.ask", model_stub())
    with conn_factory() as conn:
        for number in range(12):
            task = add_task(conn, 1, f"Задача номер {number}", NOW)
            start_session(conn, 1, task, NOW)

    child_login()
    # На рабочем экране — только последние восемь, и это правильно.
    ask = client.get("/child/1/ask").text
    assert "Задача номер 11" in ask
    assert "Задача номер 0" not in ask

    # А в истории доступны все, включая самые старые.
    first = client.get("/child/1/history").text
    assert "Задача номер 0" in first
    assert "из 12" in first

    # И фильтр незавершённого: именно они теряются первыми.
    only_open = client.get("/child/1/history?only=open").text
    assert "Задача номер 0" in only_open


def test_history_pages_through_a_long_list(client, child_login, conn_factory):
    from app.tutor.store import add_task, start_session

    with conn_factory() as conn:
        for number in range(25):
            task = add_task(conn, 1, f"Задача номер {number}", NOW)
            start_session(conn, 1, task, NOW)

    child_login()
    assert "Задача номер 0" not in client.get("/child/1/history").text
    later = client.get("/child/1/history?offset=20").text
    assert "Задача номер 0" in later
    assert "Показать ещё" not in later, "дальше ничего нет"


def test_history_offset_past_the_end_shows_the_last_page(client, child_login, conn_factory):
    """После удаления записей ссылка листания вела за конец списка.

    Было двадцать пять разборов, родитель удалил пять — и `offset=20` давал
    «Показаны 21–20 из 20» над пустым списком.
    """
    from app.tutor.store import add_task, start_session

    with conn_factory() as conn:
        for number in range(20):
            task = add_task(conn, 1, f"Задача номер {number}", NOW)
            start_session(conn, 1, task, NOW)

    child_login()
    page = client.get("/child/1/history?offset=20").text
    assert "Задача номер 0" in page
    assert "Показаны 1–20 из 20" in page
    assert "Новее" not in page, "это и есть первая страница"


def test_a_parent_viewing_a_session_does_not_score_the_child(
    client, child_login, parent_login, conn_factory
):
    """Формы на детском экране были полностью рабочими и от имени родителя.

    Проверка интерфейса или показ «смотри, как надо» молча увеличивали детские
    очки и мастерство: нажатие обычного «Проверить» происхождения не сохраняло,
    в отличие от реплики взрослого, которая помечена явно.
    """
    child_login()
    created = client.post(
        "/child/1/ask", data={"text": "Найди 3/4 от 20"}, follow_redirects=False
    )
    session_url = created.headers["location"]

    parent_login()
    page = client.get(session_url).text
    assert "Просмотр ученика" in page
    assert "Это мой ответ — проверить" not in page, "детские формы родителю не показываются"
    # А сервер отвергает такой ответ и напрямую: экран — не единственный вход.
    refused = client.post(f"{session_url}/answer", data={"given": "15"})
    assert refused.status_code == 400
    # «Следующий шаг» — такое же действие ученика: лестница его, а не родителя.
    assert client.post(f"{session_url}/hint", data={"advance": "true"}).status_code == 400

    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM mastery").fetchone()[0] == 0
        last = conn.execute(
            "SELECT ended_at, stage FROM session ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert last["ended_at"] is None
        assert last["stage"] == 1, "ступень двигает только сам ученик"

    # Свой канал у взрослого остаётся и помечается явно.
    client.post(f"{session_url}/reply", data={"note": "Посмотри на знаменатель"})
    assert "Взрослый" in client.get(session_url).text


@pytest.fixture
def book_with_two_chapters(client, conn_factory):
    """Учебник с двумя главами; текущей отмечена ПЕРВАЯ. client первым."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_chapter, add_textbook, set_current_chapter

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(conn, subject, "Математика 5 класс")
        first = add_chapter(conn, book, "Натуральные числа", number="§ 1")
        second = add_chapter(conn, book, "Дроби", number="§ 7", page_from=16)
        set_current_chapter(conn, book, first)
    return {"book": book, "first": first, "second": second}


def test_a_question_from_a_chapter_keeps_that_chapter(
    client, child_login, book_with_two_chapters, conn_factory
):
    """Переход нёс только книгу и место, а глава выбиралась заново по отметке.

    Ребёнок спрашивает из второй главы, текущей отмечена первая — в
    `task.chapter_id` записывалась первая: ей же начислялись результаты, а
    помощник получал правило другой темы.
    """
    second = book_with_two_chapters["second"]
    child_login()

    client.post(
        "/child/1/ask",
        data={
            "text": "Не понял пример",
            "book_id": str(book_with_two_chapters["book"]),
            "chapter_id": str(second),
        },
        follow_redirects=False,
    )

    with conn_factory() as conn:
        written = conn.execute(
            "SELECT chapter_id FROM task ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert written["chapter_id"] == second


def test_a_chapter_of_another_child_is_refused(
    client, child_login, conn_factory, book_with_two_chapters
):
    """Глава проверяется на принадлежность — как книга и предмет, и до модели."""
    from app.profile.store import add_child, add_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        other = add_child(
            conn, "Младший", grade=1, login="mladshiy", password="пароль-мл", now=NOW
        )
        foreign_book = add_textbook(
            conn, add_subject(conn, other, "Чтение", year=2026), "Букварь"
        )
        foreign = add_chapter(conn, foreign_book, "Буква А")

    child_login()
    refused = client.post(
        "/child/1/ask",
        data={
            "text": "Задача",
            "book_id": str(book_with_two_chapters["book"]),
            "chapter_id": str(foreign),
        },
        follow_redirects=False,
    )

    assert refused.status_code == 404


def test_the_chapter_screen_offers_the_printed_page(
    client, child_login, book_with_two_chapters, conn_factory
):
    """Переход «разобрать отсюда» называет ПЕЧАТНУЮ страницу, а не лист файла.

    Ссылка подставляла физическую `page_from`, а `page_text_for` трактовала её
    как печатную и прибавляла `page_offset` второй раз: при листе 16 и
    смещении +2 в контекст уезжал лист 18.
    """
    from app.textbooks.store import set_page_offset

    with conn_factory() as conn:
        set_page_offset(conn, book_with_two_chapters["book"], 2)

    child_login()
    page = client.get(f"/child/1/chapter/{book_with_two_chapters['second']}").text
    book = client.get(f"/child/1/book/{book_with_two_chapters['book']}").text

    assert "place=с.+14" in page
    assert f"chapter_id={book_with_two_chapters['second']}" in page
    assert "<small>с. 14</small>" in book


def test_discussing_a_quiz_mistake_keeps_the_known_answer(
    client, child_login, conn_factory, monkeypatch
):
    """Эталон вопроса известен заранее и solver'ом не переписывается.

    Задача для разбора создавалась с `answer` из `quiz_item`, но инициализация
    звала solver безусловно: у вопроса «2+2» эталон 4 становился тем, что
    ответила модель, и ребёнок получал разные проверки одного вопроса.
    """
    from app.tutor.store import add_task

    asked: list[str] = []

    def watching(conn, role, messages, **kwargs):
        asked.append(role)
        return Reply("999" if role == "solver" else "Подсказка", "gemma4:12b", 5, 5, 0.0)

    monkeypatch.setattr("app.tutor.store.ask", watching)

    with conn_factory() as conn:
        task = add_task(conn, 1, "2+2", NOW, answer="4")
        quiz = conn.execute(
            "INSERT INTO quiz (child_id, created_at) VALUES (1, ?)", (NOW.isoformat(),)
        ).lastrowid
        item = conn.execute(
            "INSERT INTO quiz_item (quiz_id, statement, answer, discussion_task_id)"
            " VALUES (?, '2+2', '4', ?)",
            (quiz, task),
        ).lastrowid
        conn.commit()

    child_login()
    client.post(
        f"/quiz/item/{item}/discuss", data={"quiz_id": str(quiz)}, follow_redirects=False
    )

    assert "solver" not in asked, "готовый эталон не пересчитывается"
    with conn_factory() as conn:
        kept = conn.execute("SELECT answer FROM task WHERE id = ?", (task,)).fetchone()
    assert kept["answer"] == "4"


def test_only_one_request_fills_a_new_session(client, conn_factory, accounts):
    """Пустая история правдива у ОБОИХ одновременных запросов.

    `start_session` делал однократной запись разбора, но не всю операцию: оба
    видели пустую историю и оба входили в `solve`/`hint` — две оплаченные
    генерации на одну задачу. Право на наполнение берётся заявкой, и здесь
    проверены все три её состояния: занята, снята после неудачи, не нужна.
    """
    from datetime import timedelta

    from app.tutor.store import (
        _remember,
        add_task,
        claim_new_session,
        release_new_session,
        start_session,
    )

    with conn_factory() as conn:
        task = add_task(conn, 1, "Задача", NOW)
        session = start_session(conn, 1, task, NOW)

        # Одновременные запросы: право достаётся ровно одному.
        assert claim_new_session(conn, session, NOW) is True
        assert claim_new_session(conn, session, NOW) is False

        # Не получилось — заявка снимается, иначе разбор стоял бы пустым и
        # занятым, а ребёнок смотрел бы на экран без единой реплики.
        release_new_session(conn, session)
        assert claim_new_session(conn, session, NOW) is True

        # Разбор с репликами занимать нечего — он уже начат, даже спустя часы.
        _remember(conn, session, "helper", "Что известно?", NOW)
        assert claim_new_session(conn, session, NOW + timedelta(hours=2)) is False


def test_drafts_page_on_their_own_count(client, child_login, conn_factory):
    """Листание черновиков зависело от числа РАЗБОРОВ.

    При двадцати одном черновике и нуле разборов кнопки не появлялось вовсе, и
    двадцать первый черновик оставался недостижим из интерфейса.
    """
    from app.tutor.store import add_task

    with conn_factory() as conn:
        for number in range(21):
            add_task(conn, 1, f"Черновик номер {number}", NOW, status="draft")

    child_login()
    page = client.get("/child/1/history").text

    assert "Черновик номер 20" in page, "свежие — на первой странице"
    assert "Черновик номер 0" not in page
    assert "drafts=20" in page, "кнопка к старым черновикам есть"
    assert "Черновик номер 0" in client.get("/child/1/history?drafts=20").text


def test_paging_one_history_list_keeps_the_others_in_place(
    client, child_login, conn_factory
):
    """Ссылка листания несла только свой параметр.

    «Новее» у черновиков уводило из «Незаконченных» во «Все» и сбрасывало
    страницу разборов; листание разборов — страницы черновиков и тестов.
    """
    import html
    import re
    from urllib.parse import parse_qs, urlsplit

    from app.tutor.store import add_task, start_session

    with conn_factory() as conn:
        for number in range(21):
            add_task(conn, 1, f"Черновик номер {number}", NOW, status="draft")
            # Сдвиг за концом списка приводится к последней странице, поэтому
            # `offset=20` держится только на двадцати одном настоящем разборе.
            start_session(conn, 1, add_task(conn, 1, f"Задача номер {number}", NOW), NOW)

    child_login()
    page = client.get("/child/1/history?only=open&offset=20&drafts=20").text
    newer = [
        parse_qs(urlsplit(html.unescape(href)).query)
        for href in re.findall(r'href="([^"]*)">Новее<', page)
    ]

    sessions, drafts = newer
    assert sessions == {"only": ["open"], "drafts": ["20"]}
    assert drafts == {"only": ["open"], "offset": ["20"]}


def test_older_quizzes_are_reachable_from_the_history(client, child_login, conn_factory):
    """Список тестов обрывался на пяти прямо на экране заданий."""
    with conn_factory() as conn:
        for _ in range(7):
            conn.execute(
                "INSERT INTO quiz (child_id, created_at) VALUES (1, ?)",
                (NOW.isoformat(),),
            )
        conn.commit()

    child_login()

    assert "Все тесты" in client.get("/child/1/homework").text
    assert client.get("/child/1/history").text.count('href="/quiz/') == 7


def test_the_dashboard_does_not_call_an_adults_confirmation_a_self_report(
    client, parent_login, conn_factory, accounts
):
    """«Отмечено самим» — кнопка ребёнка «я решил сам», и только она.

    Счёт шёл как «всё, что не `checked`», поэтому в самоотчёт ребёнка попадали и
    решение, подтверждённое взрослым (`parent`), и разбор без источника вовсе.
    Тот же счётчик дважды: здесь для экрана и в `motivation.standing` для очков.
    """
    from app.tutor.store import add_task, finish, start_session

    with conn_factory() as conn:
        for number, source in enumerate(("checked", "self_report", "parent"), start=1):
            task = add_task(conn, 1, f"Задача {number}", NOW, answer="15")
            session = start_session(conn, 1, task, NOW)
            finish(conn, session, 1, "solved", NOW, source=source)

    parent_login()
    page = client.get("/parent/progress/1").text

    assert "<strong>1</strong><span>отмечено самим</span>" in page
    assert "<strong>1</strong><span>решено с проверкой</span>" in page
    assert "<strong>3</strong><span>разборов</span>" in page
