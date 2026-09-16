"""Панель «Система»: владелец должен заметить протухшую копию до того, как она понадобится."""

from datetime import UTC, datetime

NOW = datetime(2026, 9, 16, 10, 0, tzinfo=UTC)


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


def test_system_screen_separates_features_from_infrastructure(
    client, parent_login, conn_factory, monkeypatch
):
    """База в порядке, а подсказки не работают — экран это показывает.

    Готовность проверяла БД, схему, файлы и копии, и при недоступной модели
    «Система» выглядела исправной, хотя главное учебное действие не работало.
    """
    from app.features import note, states

    parent_login()
    page = client.get("/parent/system").text
    assert "Что сейчас работает" in page
    # «Не проверялось» — отдельный ответ: у свежего сервиса оснований обещать
    # исправность нет.
    assert "Ещё не проверялось" in page

    with conn_factory() as conn:
        note(conn, "hints", ok=False, moment=NOW)
        assert [row["state"] for row in states(conn) if row["key"] == "hints"] == ["failed"]

    assert "Не ответило" in client.get("/parent/system").text
