"""Отправка формы из браузера должна приводить на страницу, а не на JSON.

Проверять именно Location, а не код 200: с follow_redirects (по умолчанию)
клиент послушно идёт по редиректу и отдаёт 200 в обоих случаях — и когда
пользователь попадает на экран, и когда ему в лицо прилетает {"role": "parent"}.
"""


def test_login_leads_to_app_not_json(client, accounts):
    response = client.post(
        "/login",
        data={"login": "mama", "password": "секрет-родителя"},
        follow_redirects=False,
    )

    assert response.status_code == 303, "форма входа отдаёт JSON вместо перехода"
    assert response.headers["location"] == "/"


def test_child_login_leads_to_own_card(client, accounts):
    response = client.post(
        "/login",
        data={"login": "syn", "password": "пароль-сына"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_logout_leads_to_login_page(client, parent_login):
    parent_login()

    response = client.post("/logout", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_parent_root_leads_to_settings_page(client, parent_login):
    """Старый технический URL не должен показывать человеку JSON."""
    parent_login()

    response = client.get("/parent/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/parent/children"


def test_parent_forms_return_to_parent_page(client, parent_login):
    parent_login()

    for path, data in [
        (
            "/parent/children",
            {"name": "Младший", "grade": "1", "login": "mladshiy", "password": "пароль"},
        ),
        ("/parent/teachers", {"full_name": "Иванова Мария Петровна"}),
        ("/parent/accounts", {"login": "babushka", "password": "пароль-бабушки", "role": "parent",
                              "current_password": "секрет-родителя"}),
        ("/parent/accounts/password", {"account_id": "1", "password": "новый пароль",
                                       "current_password": "секрет-родителя"}),
    ]:
        response = client.post(path, data=data, follow_redirects=False)

        assert response.status_code == 303, f"{path} отдаёт JSON вместо возврата на страницу"
        assert response.headers["location"] == "/parent/children", path


def test_learning_forms_return_to_the_pupils_own_screen(client, parent_login):
    """Предмет, учебник и глава принадлежат ученику — возврат на его экран.

    Раньше все они возвращали на общий список настроек, где надо было заново
    искать нужного ребёнка среди чужих записей. Возврат ещё и раскрывает тот
    предмет, в котором работали: предметы на экране свёрнуты, и без этого
    каждая форма схлопывала работу обратно.
    """
    parent_login()

    for path, data in [
        ("/parent/subjects", {"child_id": "1", "name": "Математика", "year": "2026"}),
        ("/parent/textbooks", {"subject_id": "1", "title": "Математика 5 класс", "child_id": "1"}),
        ("/parent/chapters", {"textbook_id": "1", "title": "Дроби", "child_id": "1"}),
    ]:
        response = client.post(path, data=data, follow_redirects=False)

        assert response.status_code == 303, path
        assert response.headers["location"] == "/parent/child/1?open=1#subject-1", path


def test_forms_about_one_pupil_return_to_that_pupils_card(client, parent_login, conn_factory):
    """Вход ученика правят из его карточки — туда же и возврат.

    Возврат на общий экран настроек после каждой правки уводил бы родителя со
    страницы, ради которой он её и делал: логин, пароль и «выйти на всех
    устройствах» живут в карточке ученика.
    """
    parent_login()
    with conn_factory() as conn:
        account_id = conn.execute(
            "SELECT id FROM account WHERE child_id = 1"
        ).fetchone()["id"]

    for path, data in [
        ("/parent/accounts/login", {"account_id": account_id, "login": "syn2", "child_id": "1"}),
        (
            "/parent/accounts/password",
            {"account_id": account_id, "password": "новый пароль", "child_id": "1",
             "current_password": "секрет-родителя"},
        ),
        ("/parent/accounts/end-sessions", {"account_id": account_id, "child_id": "1"}),
    ]:
        response = client.post(path, data=data, follow_redirects=False)

        assert response.status_code == 303, path
        assert response.headers["location"] == "/child/1", path


def test_parent_page_links_to_own_section_and_child_cards(client, parent_login):
    """Без ссылки родительский раздел из браузера недостижим."""
    parent_login()

    page = client.get("/")

    assert "/parent/children" in page.text


def test_child_card_has_way_back_for_parent(client, parent_login):
    parent_login()

    page = client.get("/child/1")

    assert 'href="/"' in page.text
