def test_root_lists_children_for_parent(client, parent_login):
    parent_login()
    client.post(
        "/parent/children",
        data={"name": "Младший", "grade": "1", "login": "mladshiy", "password": "пароль"},
    )

    page = client.get("/")

    assert page.status_code == 200
    assert "Младший" in page.text


def test_root_takes_child_straight_to_own_card(client, child_login):
    """Ребёнку не показывают список — он и так знает, кто он."""
    child_login()

    page = client.get("/", follow_redirects=True)

    assert page.status_code == 200
    assert "Старший" in page.text


def test_child_card_shows_subject_and_teacher(client, parent_login):
    parent_login()
    client.post("/parent/teachers", data={"full_name": "Иванова Мария Петровна"})
    client.post(
        "/parent/subjects",
        data={"child_id": "1", "name": "Математика", "year": "2026", "teacher_id": "1"},
    )

    page = client.get("/child/1")

    assert "Математика" in page.text
    assert "Иванова Мария Петровна" in page.text


def test_child_card_404_for_unknown_child(client, parent_login):
    parent_login()
    assert client.get("/child/42").status_code == 404


def test_anonymous_sees_no_screens(client):
    assert client.get("/").status_code == 403
    assert client.get("/child/1").status_code == 403
    assert client.get("/parent/children").status_code == 403


def test_current_chapter_is_set_through_web(client, parent_login, conn_factory):
    """Без роута создания главы отмечать текущую главу нечего — а это пункт приёмки."""
    parent_login()
    client.post("/parent/subjects", data={"child_id": "1", "name": "Математика", "year": "2026"})
    client.post("/parent/textbooks", data={"subject_id": "1", "title": "Математика 5 класс"})
    client.post("/parent/chapters", data={"textbook_id": "1", "title": "Натуральные числа"})
    client.post("/parent/chapters", data={"textbook_id": "1", "title": "Дроби"})

    # Формы отвечают переходом на страницу, а не идентификатором: номер главы
    # родитель берёт из списка глаз, тест — из базы.
    with conn_factory() as conn:
        second = conn.execute(
            "SELECT id FROM chapter WHERE title = 'Дроби'"
        ).fetchone()["id"]

    marked = client.post(
        "/parent/chapters/current",
        data={"textbook_id": "1", "chapter_id": str(second)},
    )

    assert marked.status_code == 200
    assert "Дроби" in client.get("/child/1").text


def test_parent_page_has_forms(client, parent_login):
    parent_login()

    page = client.get("/parent/children")

    assert page.status_code == 200
    assert "<form" in page.text


def test_parent_page_uses_names_instead_of_numeric_ids(client, parent_login):
    """Связи выбираются по понятным именам, а не по id из отдельного списка."""
    parent_login()
    client.post("/parent/teachers", data={"full_name": "Иванова Мария Петровна"})
    client.post(
        "/parent/subjects",
        data={"child_id": "1", "name": "Математика", "year": "2026", "teacher_id": "1"},
    )

    # Ребёнок больше не выбирается списком: предмет заводится внутри ученика,
    # и его номер приходит скрытым полем.
    page = client.get("/parent/child/1")

    assert '<select name="child_id"' not in page.text
    assert 'name="child_id" value="1"' in page.text
    assert "Иванова Мария Петровна" in page.text
    assert "Математика" in page.text


def test_textbook_edition_and_year_are_saved_through_web(
    client, parent_login, conn_factory
):
    """Редакция учебника — контракт: без неё номера задач могут не совпасть."""
    parent_login()
    client.post(
        "/parent/subjects",
        data={"child_id": "1", "name": "Математика", "year": "2026"},
    )
    client.post(
        "/parent/textbooks",
        data={
            "subject_id": "1",
            "title": "Математика 5 класс",
            "authors": "Виленкин",
            "edition": "2-е издание",
            "year": "2025",
        },
    )

    with conn_factory() as conn:
        book = conn.execute(
            "SELECT edition, year FROM textbook WHERE title = 'Математика 5 класс'"
        ).fetchone()

    assert dict(book) == {"edition": "2-е издание", "year": 2025}


def test_current_chapter_rejects_mismatched_textbook(
    client, parent_login, conn_factory
):
    """Ошибочная пара id не должна молча снимать верную текущую главу."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_chapter, add_textbook, set_current_chapter

    parent_login()
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", 2026)
        first_book = add_textbook(conn, subject, "Книга 1")
        second_book = add_textbook(conn, subject, "Книга 2")
        first_chapter = add_chapter(conn, first_book, "Глава 1")
        second_chapter = add_chapter(conn, second_book, "Глава 2")
        set_current_chapter(conn, first_book, first_chapter)

    rejected = client.post(
        "/parent/chapters/current",
        data={"textbook_id": first_book, "chapter_id": second_chapter},
    )

    with conn_factory() as conn:
        current = conn.execute(
            "SELECT id FROM chapter WHERE textbook_id = ? AND is_current = 1", (first_book,)
        ).fetchone()

    assert rejected.status_code == 400
    assert current is not None and current["id"] == first_chapter


def test_parent_creates_pupil_with_a_working_login(client, parent_login):
    """Ученик заводится одной формой и сразу может войти — второго шага нет."""
    parent_login()

    created = client.post(
        "/parent/children",
        data={"name": "Младший", "grade": "1", "login": "doch", "password": "пароль-дочери"},
    )

    assert created.status_code == 200
    client.post("/logout")
    assert client.post("/login", data={"login": "doch", "password": "пароль-дочери"}).status_code == 200
    assert client.get("/child/1").status_code == 404, "чужая карточка не видна"


def test_counts_are_written_in_readable_russian(client, child_login, monkeypatch):
    """«1 реплик» на экране разборов резало глаз — число склоняется со словом."""
    from app.llm import Reply
    from app.web.deps import plural

    assert plural(1, "реплика", "реплики", "реплик") == "1 реплика"
    assert plural(2, "реплика", "реплики", "реплик") == "2 реплики"
    assert plural(5, "реплика", "реплики", "реплик") == "5 реплик"
    assert plural(11, "реплика", "реплики", "реплик") == "11 реплик", "одиннадцать — не «одна»"
    assert plural(21, "реплика", "реплики", "реплик") == "21 реплика"
    assert plural(112, "реплика", "реплики", "реплик") == "112 реплик"

    monkeypatch.setattr(
        "app.tutor.store.ask", lambda *a, **k: Reply("Что известно?", "m", 1, 1, 0.0)
    )
    child_login()
    client.post("/child/1/ask", data={"text": "Задача"}, follow_redirects=False)

    assert "1 реплика" in client.get("/child/1/ask").text


def test_child_card_counts_workbooks_apart_from_textbooks(
    client, parent_login, conn_factory
):
    """«Раздельно» — это два списка на экране, а не два запроса в базу."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        add_textbook(conn, subject, "Математика 5 класс")
        add_textbook(conn, subject, "Тетрадь по математике 5 класс", kind="workbook")

    parent_login()
    page = client.get("/child/1")

    assert "Рабочие тетради" in page.text
    assert "Математика 5 класс" in page.text
    assert "Тетрадь по математике 5 класс" in page.text


def test_a_workbook_can_be_marked_as_current(client, parent_login, conn_factory):
    """Владелец просил отмечать место и в тетради — форма у неё появляется."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        workbook = add_textbook(conn, subject, "Тетрадь", kind="workbook")
        add_chapter(conn, workbook, "Упражнения 1-20", number="1")

    parent_login()
    page = client.get("/child/1")

    assert "Упражнения 1-20" in page.text


def test_a_subject_without_a_workbook_says_so(client, parent_login, conn_factory):
    """У предмета с учебником и без тетради — строка и кнопка «Подобрать»."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(conn, subject, "Математика. 5 класс")

    parent_login()
    page = client.get("/parent/child/1")

    assert "Рабочей тетради нет" in page.text
    assert f"/parent/books/{book}/companion" in page.text


def test_a_subject_with_a_workbook_is_quiet(client, parent_login, conn_factory):
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        add_textbook(conn, subject, "Математика. 5 класс")
        add_textbook(conn, subject, "Тетрадь", kind="workbook")

    parent_login()
    page = client.get("/parent/child/1")

    assert "Рабочей тетради нет" not in page.text


def test_parent_adds_a_workbook_through_the_form(client, parent_login, conn_factory):
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)

    parent_login()
    client.post(
        "/parent/textbooks",
        data={
            "subject_id": str(subject),
            "child_id": "1",
            "title": "Тетрадь по математике",
            "kind": "workbook",
        },
    )

    with conn_factory() as conn:
        row = conn.execute(
            "SELECT kind FROM textbook WHERE title = ?", ("Тетрадь по математике",)
        ).fetchone()
    assert row["kind"] == "workbook"


def test_a_book_without_an_isbn_says_the_edition_is_unverifiable(
    client, parent_login, conn_factory
):
    """Пустой ISBN выглядел на экране ровно как заполненный.

    ISBN — единственное, чем различаются вёрстки одного учебника, и по нему же
    сервис решает, приложить ли найденный файл. Незаполненный, он молча
    отключал обе проверки: в записи «Часть 1» спокойно лежал файл части 2.
    """
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        add_textbook(conn, subject, "Математика. 5 класс. Часть 1")

    parent_login()
    page = client.get("/parent/child/1")

    assert "ISBN не указан" in page.text
    assert "издание проверить нечем" in page.text


def test_a_book_with_an_isbn_shows_it_instead_of_the_warning(
    client, parent_login, conn_factory
):
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        add_textbook(conn, subject, "Математика. 5 класс", isbn="978-5-09-102538-5")

    parent_login()
    page = client.get("/parent/child/1")

    assert "9785091025385" in page.text
    assert "ISBN не указан" not in page.text


def _current_tab(page: str) -> list[str]:
    """Подписи пунктов полосы ученика, помеченных текущими."""
    import re

    return re.findall(r'aria-current="page" href="[^"]*">([^<]+)</a>', page)


def test_the_pupil_bar_marks_the_screen_the_parent_is_on(client, parent_login):
    """«Учёба», «Успехи» и «Данные» — один раздел родителя и три разных экрана.

    Полоса считала активность по `active_page`, у всех трёх равному `parent`:
    «Учёба» подсвечивалась и на «Успехах», и на «Данных», а у самих этих
    ссылок условия активности не было вовсе.
    """
    parent_login()

    setup = client.get("/parent/child/1").text
    assert _current_tab(setup) == ["Учёба"]
    assert _current_tab(client.get("/parent/progress/1").text) == ["Успехи"]
    assert _current_tab(client.get("/parent/data/1").text) == ["Данные"]
    assert _current_tab(client.get("/child/1").text) == ["Обзор"]

    # И те же ссылки большим блоком в шапке настройки — вторая порция того же
    # самого: на телефоне они занимали лишнюю строку, а выбор не добавляли.
    assert setup.count('href="/parent/progress/1"') == 1
    assert setup.count('href="/parent/data/1"') == 1
