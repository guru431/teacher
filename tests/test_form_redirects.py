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
        ("/parent/children", {"name": "Младший", "grade": "1"}),
        ("/parent/teachers", {"full_name": "Иванова Мария Петровна"}),
        ("/parent/subjects", {"child_id": "1", "name": "Математика", "year": "2026"}),
        ("/parent/textbooks", {"subject_id": "1", "title": "Математика 5 класс"}),
        ("/parent/chapters", {"textbook_id": "1", "title": "Дроби"}),
        ("/parent/chapters/current", {"textbook_id": "1", "chapter_id": "1"}),
        ("/parent/accounts", {"login": "doch", "password": "пароль-дочери", "child_id": "2"}),
        ("/parent/accounts/password", {"account_id": "1", "password": "новый пароль"}),
    ]:
        response = client.post(path, data=data, follow_redirects=False)

        assert response.status_code == 303, f"{path} отдаёт JSON вместо возврата на страницу"
        assert response.headers["location"] == "/parent/children", path


def test_parent_page_links_to_own_section_and_child_cards(client, parent_login):
    """Без ссылки родительский раздел из браузера недостижим."""
    parent_login()

    page = client.get("/")

    assert "/parent/children" in page.text


def test_child_card_has_way_back_for_parent(client, parent_login):
    parent_login()

    page = client.get("/child/1")

    assert 'href="/"' in page.text
