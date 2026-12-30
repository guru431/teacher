"""Вход ученика — часть самого ученика, а не отдельная запись рядом с ним."""

from datetime import UTC, datetime

from tests.conftest import confirmation_form
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)


def test_card_shows_the_login_to_the_parent(client, parent_login):
    parent_login()

    page = client.get("/child/1")

    assert "Вход ученика" in page.text
    assert "syn" in page.text
    assert "Выйти на всех устройствах" in page.text


def test_card_does_not_show_login_controls_to_the_child(client, child_login):
    """Свой логин ребёнок и так знает, а отзыв доступа — родительское дело."""
    child_login()

    page = client.get("/child/1")

    assert page.status_code == 200
    assert "Выйти на всех устройствах" not in page.text
    assert "Сменить пароль" not in page.text


def test_pupil_without_a_login_gets_a_form_to_add_one(client, parent_login, conn_factory):
    """Ученики, заведённые до объединения, доживают: вход добавляется задним числом."""
    with conn_factory() as conn:
        conn.execute("INSERT INTO child (name, grade) VALUES ('Довесок', 3)")
        conn.commit()
        orphan = conn.execute("SELECT id FROM child WHERE name = 'Довесок'").fetchone()["id"]
    parent_login()

    page = client.get(f"/child/{orphan}")

    assert "Входа пока нет" in page.text

    added = client.post(
        "/parent/accounts",
        data={"role": "child", "child_id": orphan, "login": "dovesok", "password": "пароль"},
        follow_redirects=False,
    )

    assert added.status_code == 303
    assert added.headers["location"] == f"/child/{orphan}"


def test_child_login_cannot_be_deleted_on_its_own(client, parent_login, conn_factory):
    """Иначе вернулось бы ровно то, чего больше не бывает: ученик без входа."""
    parent_login()
    with conn_factory() as conn:
        account_id = conn.execute("SELECT id FROM account WHERE child_id = 1").fetchone()["id"]

    refused = client.post(f"/parent/delete/account/{account_id}",
                          data={"current_password": "секрет-родителя"})

    assert refused.status_code == 409
    assert "вместе с самим учеником" in refused.text
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM account WHERE child_id = 1").fetchone()[0] == 1


def test_deleting_the_pupil_takes_the_login_with_it(client, parent_login, conn_factory):
    parent_login()

    path = "/parent/delete/child/1"
    client.post(path, data=confirmation_form(client.get(path)), follow_redirects=False)

    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM account WHERE child_id = 1").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM account").fetchone()[0] == 1, "родитель остался"


def test_parent_login_is_still_deletable(client, parent_login, conn_factory):
    """Запрет касается только детских входов: второй родительский удаляется."""
    parent_login()
    client.post(
        "/parent/accounts",
        data={"role": "parent", "login": "papa", "password": "пароль-папы",
              "current_password": "секрет-родителя"},
    )
    with conn_factory() as conn:
        papa = conn.execute("SELECT id FROM account WHERE login = 'papa'").fetchone()["id"]

    path = f"/parent/delete/account/{papa}"
    removed = client.post(path, data=confirmation_form(client.get(path)), follow_redirects=False)

    assert removed.status_code == 303
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM account WHERE login = 'papa'").fetchone()[0] == 0


def test_family_screen_offers_only_adult_logins(client, parent_login):
    """В общем разделе — только взрослые входы: детский заводится внутри ученика."""
    parent_login()

    page = client.get("/parent/children")

    assert "Родительские входы" in page.text
    assert "Логин ученика" in page.text, "логин задаётся при добавлении ученика"
    assert '<select name="child_id"' not in page.text


def test_pupil_screen_holds_the_login_controls(client, parent_login):
    parent_login()

    page = client.get("/parent/child/1")

    assert "syn" in page.text
    assert "Выйти на всех устройствах" in page.text
