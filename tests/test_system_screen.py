"""Панель «Система»: владелец должен заметить протухшую копию до того, как она понадобится."""


def test_system_screen_is_parent_only(client, child_login):
    child_login()

    assert client.get("/parent/system").status_code == 403


def test_system_screen_warns_when_there_are_no_backups(client, parent_login):
    parent_login()

    page = client.get("/parent/system")

    assert page.status_code == 200
    assert "Ни одной копии ещё нет" in page.text


def test_system_screen_shows_a_fresh_backup(client, parent_login, conn_factory):
    from app.backup import backup_database
    from app.clock import now
    from app.config import get_settings

    parent_login()
    settings = get_settings()
    backup_database(settings.db_path, settings.backup_dir, now())

    page = client.get("/parent/system")

    assert "Последняя копия сделана" in page.text
    assert "всего копий: 1" in page.text


def test_system_screen_does_not_leak_paths_or_keys(client, parent_login):
    parent_login()

    page = client.get("/parent/system")

    assert "TEACHER_" not in page.text
    assert "/opt/other-apps" not in page.text
