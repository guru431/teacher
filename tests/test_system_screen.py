"""Панель «Система»: владелец должен заметить протухшую копию до того, как она понадобится."""

from datetime import UTC, datetime, timedelta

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
    settings.backup_dir.mkdir(parents=True)
    backup_database(settings.db_path, settings.backup_dir, now())

    page = client.get("/parent/system")

    assert "Последняя копия сделана" in page.text
    assert "всего копий: 1" in page.text


def test_system_screen_does_not_leak_paths_or_keys(client, parent_login):
    parent_login()

    page = client.get("/parent/system")

    assert "TEACHER_" not in page.text
    assert "/opt/other-apps" not in page.text


def test_backup_staleness_matches_readiness_at_the_exact_boundary(
    client, parent_login, monkeypatch,
):
    from app.backup import backup_database
    from app.config import get_settings
    import app.main
    from app.web import routes_parent

    parent_login()
    settings = get_settings()
    settings.backup_dir.mkdir(parents=True)
    backup_database(settings.db_path, settings.backup_dir, NOW)
    moment = NOW + timedelta(hours=48)
    monkeypatch.setattr(app.main, "now", lambda: moment)
    monkeypatch.setattr(routes_parent, "now", lambda: moment)
    assert client.get("/ready").status_code == 200
    assert "копия сделана 48 ч назад" in client.get("/parent/system").text

    moment += timedelta(seconds=1)
    assert client.get("/ready").status_code == 503
    assert "копия старше 48 ч" in client.get("/parent/system").text


def test_system_screen_distinguishes_unavailable_backup_storage(
    client, parent_login, monkeypatch,
):
    from app.web import routes_parent

    parent_login()
    monkeypatch.setattr(routes_parent, "backup_state", lambda *args: None)
    page = client.get("/parent/system")
    assert "Не удалось проверить число и свежесть копий" in page.text
    assert "Ни одной копии ещё нет" not in page.text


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
