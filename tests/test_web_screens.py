def test_root_lists_children_for_parent(client, parent_login):
    parent_login()
    client.post("/parent/children", data={"name": "Младший", "grade": "1"})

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


def test_parent_creates_child_account(client, parent_login):
    parent_login()
    client.post("/parent/children", data={"name": "Младший", "grade": "1"})

    created = client.post(
        "/parent/accounts",
        data={"login": "doch", "password": "пароль-дочери", "child_id": "2"},
    )

    assert created.status_code == 200
    client.post("/logout")
    assert client.post("/login", data={"login": "doch", "password": "пароль-дочери"}).status_code == 200
    assert client.get("/child/1").status_code == 404, "чужая карточка не видна"
