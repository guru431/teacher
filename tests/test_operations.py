"""Эксплуатация: кэш страниц, готовность и резервные копии."""

import os
import re
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from urllib.parse import urljoin

import pytest

from app.backup import BackupBroken, backup_database, stamp_of, verify_backup
from app.db import connect, migrate
from app.health import readiness_problems
from app.profile.store import add_child

# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
STAMP = datetime(2026, 8, 20, 3, 0, tzinfo=UTC)


def test_pages_with_children_are_never_cached(client, parent_login):
    """Выход удаляет cookie, но не сохранённый в браузере HTML с именами."""
    parent_login()

    for path in ("/", "/parent/children", "/child/1"):
        assert client.get(path).headers["cache-control"] == "private, no-store", path


def test_login_page_is_not_cached_either(client):
    assert client.get("/login").headers["cache-control"] == "private, no-store"


def test_static_is_versioned_and_cacheable(client):
    """Долгий кэш безопасен только потому, что ссылка меняется вместе с файлом."""
    page = client.get("/login")
    style = client.get("/static/app.css")

    assert "app.css?v=" in page.text
    assert "max-age=31536000" in style.headers["cache-control"]
    # Манифест тоже под годовым кэшем: без метки новые иконки до установленного
    # приложения не дошли бы.
    assert "manifest.webmanifest?v=" in page.text


def _png_size(response) -> tuple[int, int]:
    assert response.status_code == 200
    body = response.content
    assert body[:8] == b"\x89PNG\r\n\x1a\n", "не PNG"
    return int.from_bytes(body[16:20], "big"), int.from_bytes(body[20:24], "big")


def test_home_screen_icons_are_png(client):
    """SVG на домашний экран не берут: iPhone вместо него кладёт снимок
    страницы, Android не собирает приложение (WebAPK). Нужны растровые."""
    page = client.get("/login").text
    touch_icon = re.search(r'rel="apple-touch-icon" href="([^"]+)"', page).group(1)
    assert _png_size(client.get(touch_icon)) == (180, 180)

    manifest_url = "/static/manifest.webmanifest"
    icons = client.get(manifest_url).json()["icons"]
    sizes = {
        icon["sizes"]: _png_size(client.get(urljoin(manifest_url, icon["src"])))
        for icon in icons
        if icon["type"] == "image/png"
    }
    assert sizes == {"192x192": (192, 192), "512x512": (512, 512)}


def test_a_missing_static_file_is_not_cached_for_a_year(client):
    """В окно выкладки, между `rm -rf app` и `cp -a`, статики на диске нет.

    Планшет запоминал HTML-страницу ошибки под адресом стилей на год вперёд, и
    спасал только меняющийся `?v=` — неявная зависимость от того, что mtime
    файлам выставляет `git archive`.
    """
    missing = client.get("/static/нет-такого-файла.css")

    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "private, no-store"


def test_pages_carry_the_security_headers(client):
    """Ни строки JavaScript на страницах нет — политика ничего не ломает сегодня
    и обезвреживает любой внедрённый завтра скрипт."""
    headers = client.get("/login").headers

    assert "default-src 'self'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert "base-uri 'none'" in headers["content-security-policy"]
    assert "form-action 'self'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"
    # То же значение, что уже ставит vhost: два источника не должны спорить.
    assert headers["referrer-policy"] == "no-referrer"


def test_the_policy_lets_the_child_hear_their_own_recording(client):
    """Проигрыватель получает `blob:` от файла, который ещё никуда не уходил.

    Под `default-src 'self'` браузер это запрещал, и кнопка «послушай, прежде
    чем отправлять» показывала неработающий проигрыватель: `media-src blocked
    blob` в `securitypolicyviolation`. Послабление касается только медиа —
    скрипты и кадры остаются как были.
    """
    policy = client.get("/login").headers["content-security-policy"]

    assert "media-src 'self' blob:" in policy
    assert "script-src" not in policy, "скриптам blob: не разрешён"
    assert "frame-ancestors 'none'" in policy


def test_readiness_probe_does_not_create_the_files_directory(client, settings_env):
    """Опечатка в `TEACHER_FILES_ROOT` — это неисправность, а не повод завести
    каталог на шаре и отчитаться «files в порядке»."""
    missing = settings_env / "нет-такого-каталога"

    problems = _problems(settings_env, settings_env / "teacher.db", files_root=missing)

    assert "files" in problems
    assert not missing.exists(), "проба завела каталог вместо того, чтобы сообщить о нём"


def test_backup_age_is_read_from_the_name_not_the_file_time(tmp_path):
    """mtime на CIFS ставит файловый сервер своими часами, метку в имени — debian.

    Расхождение часов уводило `/ready` в 503 при свежей копии и показывало
    родителю «сделана −3 ч назад».
    """
    import os
    from datetime import timedelta

    from app.health import backup_state

    dest = tmp_path / "backups"
    dest.mkdir()
    (dest / "teacher-20260820-030000.db").write_bytes(b"")
    wrong_clock = (STAMP + timedelta(days=400)).timestamp()
    os.utime(dest / "teacher-20260820-030000.db", (wrong_clock, wrong_clock))

    assert backup_state(dest, STAMP + timedelta(hours=5)) == (1, 5)


def test_files_without_a_readable_stamp_are_ignored(tmp_path):
    """Чужой файл в каталоге копий не должен считаться копией — `_prune` его
    тоже не трогает."""
    from app.health import backup_state

    dest = tmp_path / "backups"
    dest.mkdir()
    (dest / "teacher-заметка.db").write_bytes(b"")

    assert backup_state(dest, STAMP) == (0, None)


@pytest.fixture
def fresh_backup(client):
    """Свежая копия: без неё /ready честно отвечает 503 с контуром «backup»."""
    from app.backup import backup_database
    from app.clock import now
    from app.config import get_settings

    settings = get_settings()
    settings.backup_dir.mkdir(parents=True)
    backup_database(settings.db_path, settings.backup_dir, now())
    return settings


def _problems(settings_env, db_path, **overrides):
    """Проверки контуров БД: копия подсовывается свежей, чтобы не мешала."""
    from app.health import backup_state

    return readiness_problems(
        db_path,
        overrides.get("files_root", settings_env / "files"),
        MIGRATIONS,
        backup=backup_state(
            overrides.get("backup_dir", settings_env / "backups"),
            overrides.get("moment", STAMP),
        ),
    )


def test_ready_is_green_on_a_healthy_service(client, fresh_backup):
    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "problems": []}


def test_ready_notices_a_broken_database(client, settings_env, fresh_backup):
    """/health отвечает 200 и с нечитаемой базой — этим он и бесполезен."""
    broken = settings_env / "нет-такого-каталога" / "teacher.db"

    problems = _problems(settings_env, broken, backup_dir=fresh_backup.backup_dir)

    assert "database" in problems


def test_ready_degrades_if_the_database_directory_cannot_be_created(
    client, fresh_backup, monkeypatch,
):
    from dataclasses import replace

    blocked = fresh_backup.db_path.parent / "file-instead-of-directory"
    blocked.touch()
    settings = replace(fresh_backup, db_path=blocked / "teacher.db")
    monkeypatch.setattr("app.main.get_settings", lambda: settings)

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "problems": ["database"]}


def test_ready_notices_missing_migrations(client, settings_env, tmp_path, fresh_backup):
    fresh = tmp_path / "fresh.db"
    conn = connect(fresh)
    migrate(conn, MIGRATIONS)
    conn.execute("DELETE FROM schema_migrations WHERE name = '002_invariants.sql'")
    conn.commit()
    conn.close()

    problems = _problems(settings_env, fresh, backup_dir=fresh_backup.backup_dir)

    assert "migrations" in problems


def test_ready_does_not_create_a_database(tmp_path):
    from app.health import _database_problem

    missing = tmp_path / "missing" / "teacher.db"
    assert _database_problem(missing, MIGRATIONS) == "database"
    assert not missing.parent.exists()


def test_ready_rejects_read_only_database(tmp_path, migrated_template):
    from app.health import _database_problem

    readonly = tmp_path / "readonly.db"
    copyfile(migrated_template, readonly)
    readonly.chmod(stat.S_IREAD)
    try:
        if os.name == "posix" and os.geteuid() == 0:
            pytest.skip("root пишет в файл с только читаемыми битами режима")
        assert _database_problem(readonly, MIGRATIONS) == "database"
    finally:
        readonly.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_readiness_rejects_an_empty_migration_set_and_a_newer_db(client, tmp_path):
    from app.health import _database_problem
    from app.config import get_settings
    from app.db import connect

    db_path = get_settings().db_path
    empty = tmp_path / "empty-migrations"
    empty.mkdir()
    assert _database_problem(db_path, empty) == "migrations"
    assert _database_problem(db_path, empty / "missing") == "migrations"
    conn = connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                ("999_newer.sql", STAMP.isoformat()),
            )
        assert _database_problem(db_path, MIGRATIONS) == "migrations"
    finally:
        conn.close()


def test_pruning_preserves_latest_dated_copy_even_with_unrelated_matches(tmp_path):
    from app.backup import _prune

    newest = tmp_path / "teacher-20260801-120000-before-027.db"
    old = tmp_path / "teacher-20260701-120000.db"
    unrelated = tmp_path / "teacher-other.db"
    for path in (old, newest, unrelated):
        path.touch()
    assert _prune(tmp_path, 0, STAMP + timedelta(days=60)) == []
    assert _prune(tmp_path, 14, STAMP + timedelta(days=60)) == [old]
    assert newest.exists() and unrelated.exists()


def test_ready_notices_a_missing_backup(client):
    """Копий нет вовсе: единственный экземпляр семейных данных ничем не прикрыт."""
    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["problems"] == ["backup"]


def test_ready_notices_a_stale_backup(client, settings_env, fresh_backup):
    """Копия старше двух суток — это отсутствующая копия, и монитор её видит."""
    from datetime import timedelta

    from app.clock import now

    problems = _problems(
        settings_env,
        fresh_backup.db_path,
        backup_dir=fresh_backup.backup_dir,
        moment=now() + timedelta(hours=49),
    )

    assert problems == ["backup"]


def test_a_hung_share_degrades_instead_of_hanging_the_request(client, settings_env, monkeypatch):
    """Повисшая CIFS не должна вешать /ready: Apache ждёт до 300 секунд.

    Проба уходит в отдельный поток и не ждёт дольше SHARE_TIMEOUT; ответ —
    честный degraded, а не растущая очередь запросов на зависшем IO.
    """
    import time

    import app.health as health

    monkeypatch.setattr(health, "SHARE_TIMEOUT", 0.05)
    monkeypatch.setattr(health, "_write_probe", lambda _root: time.sleep(2))
    started = time.monotonic()

    problems = _problems(settings_env, settings_env / "teacher.db")

    assert "files" in problems
    assert time.monotonic() - started < 5, "запрос ждал зависшую шару"


def test_a_probe_failure_is_logged_and_can_be_retried(caplog):
    import sqlite3

    from app.health import with_deadline

    def broken_probe():
        raise sqlite3.OperationalError("probe failed")

    assert with_deadline("test-probe", broken_probe, "fallback") == "fallback"
    assert "probe failed" in caplog.text
    assert with_deadline("test-probe", lambda: "ok", "fallback") == "ok"


def test_a_probe_at_work_does_not_refuse_its_neighbour():
    """Работающая проба — не повисшая: второй запрос с тем же именем ждёт её.

    Отказ получал любой, кто пришёл, пока чужая проба ещё шла. Просмотрщик PDF
    шлёт несколько Range-запросов разом, и второй получал 404 «файл книги
    недоступен» при исправной шаре.
    """
    import threading

    import app.health as health

    entered, release = threading.Event(), threading.Event()
    answers = {}

    def slow():
        entered.set()
        release.wait(5)
        return "первый"

    first = threading.Thread(
        target=lambda: answers.update(first=health.with_deadline("book-file", slow, None))
    )
    first.start()
    assert entered.wait(5)
    threading.Timer(0.05, release.set).start()

    answers["second"] = health.with_deadline("book-file", lambda: "второй", None)
    first.join(5)

    assert answers == {"first": "первый", "second": "второй"}


def test_a_hung_probe_is_refused_at_once_and_not_started_again(monkeypatch):
    """А вот повисшая — отказ сразу и без нового потока: их не убить."""
    import threading
    import time

    import app.health as health

    monkeypatch.setattr(health, "SHARE_TIMEOUT", 0.05)
    release = threading.Event()
    started_again = []

    assert health.with_deadline("files", lambda: release.wait(5), "нет ответа") == "нет ответа"
    began = time.monotonic()
    answer = health.with_deadline(
        "files", lambda: started_again.append(1), "нет ответа", timeout=5
    )
    release.set()

    assert answer == "нет ответа"
    assert started_again == []
    assert time.monotonic() - began < 2, "срок повисшей пробы вышел — ждать её незачем"


def test_ready_says_nothing_about_paths(client):
    """Роут анонимный: наружу уходят названия проверок, а не устройство хоста."""
    body = client.get("/ready").text

    assert "/" not in body.replace("/ready", "")


def test_backup_is_a_readable_copy_with_the_same_data(tmp_path):
    source = tmp_path / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    add_child(conn, "Миша", grade=5, login="uch34", password="пароль-ученика", now=NOW)
    conn.close()

    dest = tmp_path / "backups"
    dest.mkdir()
    copy_path = backup_database(source, dest, STAMP)

    assert copy_path.name == "teacher-20260820-030000.db"
    assert verify_backup(copy_path) == len(list(MIGRATIONS.glob("*.sql")))
    restored = connect(copy_path)
    assert restored.execute("SELECT name FROM child").fetchone()["name"] == "Миша"
    restored.close()


def test_backup_keeps_only_recent_copies(tmp_path):
    source = tmp_path / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    conn.close()
    dest = tmp_path / "backups"
    dest.mkdir()

    for day in range(1, 6):
        backup_database(source, dest, STAMP.replace(day=day), keep_days=3)

    assert sorted(path.name for path in dest.glob("teacher-*.db")) == [
        "teacher-20260802-030000.db",
        "teacher-20260803-030000.db",
        "teacher-20260804-030000.db",
        "teacher-20260805-030000.db",
    ]


def test_a_failed_cleanup_does_not_fail_a_finished_backup(tmp_path, monkeypatch):
    """Шара мигнула на удалении старой копии — готовая копия провалом не стала.

    Уборка идёт после копии, и её исключение выходило из `backup_database`:
    таймер и `sync.sh` объявляли провал копии, которая уже лежала на месте.
    """
    source = tmp_path / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    conn.close()
    dest = tmp_path / "backups"
    dest.mkdir()
    old = backup_database(source, dest, STAMP.replace(day=1), keep_days=3)

    real_unlink = Path.unlink

    def share_blinks(self, *args, **kwargs):
        if self == old:
            raise OSError("Host is down")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", share_blinks)

    fresh = backup_database(source, dest, STAMP.replace(day=10), keep_days=3)

    assert verify_backup(fresh)
    assert old.exists(), "не удалившуюся копию уберёт следующая уборка"


def test_failed_backup_transfer_preserves_both_existing_copies(
    tmp_path, migrated_template, monkeypatch
):
    source = tmp_path / "teacher.db"
    copyfile(migrated_template, source)
    dest = tmp_path / "backups"
    dest.mkdir()
    retained = {
        backup_database(source, dest, STAMP - timedelta(days=1)),
        backup_database(source, dest, STAMP),
    }

    def interrupted_transfer(staged, partial):
        partial.write_bytes(b"partial")
        raise OSError("transfer interrupted")

    monkeypatch.setattr("app.backup.shutil.copyfile", interrupted_transfer)
    with pytest.raises(OSError, match="transfer interrupted"):
        backup_database(source, dest, STAMP + timedelta(days=1), max_copies=2)

    assert set(dest.iterdir()) == retained


def test_a_day_of_deploys_does_not_eat_the_history(tmp_path, migrated_template):
    """Копия перед выкладкой пишется в тот же каталог с тем же префиксом.

    При счёте по количеству день с пятнадцатью выкладками вытеснял всю
    прошлую неделю, и «14 копий» означало не две недели, а один день.
    """
    source = tmp_path / "teacher.db"
    copyfile(migrated_template, source)
    dest = tmp_path / "backups"
    dest.mkdir()
    history = {"teacher-20260803-030000.db", "teacher-20260804-030000.db"}
    history.update(f"teacher-20260815-{hour:02d}0000.db" for hour in range(14))
    for name in history:
        copyfile(migrated_template, dest / name)

    latest = backup_database(source, dest, STAMP.replace(day=15, hour=14))

    assert latest.name == "teacher-20260815-140000.db"
    assert {path.name for path in dest.glob("teacher-*.db")} == history | {latest.name}


def test_backup_never_opens_sqlite_in_the_destination(tmp_path, monkeypatch):
    """На шаре блокировки SQLite не работают: прямая запись туда повисает.

    Копия собирается и проверяется рядом с базой, на локальном диске, а на
    место уходит готовым файлом. Проверяется именно это: ни одно соединение
    SQLite не открывается по пути внутри каталога назначения.
    """
    import sqlite3 as sqlite_module

    source = tmp_path / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    conn.close()
    dest = tmp_path / "share"
    dest.mkdir()
    opened: list[str] = []
    real_connect = sqlite_module.connect

    def spy(target, *args, **kwargs):
        opened.append(str(target))
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite_module, "connect", spy)
    backup_database(source, dest, STAMP)

    assert not [path for path in opened if str(dest) in path], f"SQLite открыт на «шаре»: {opened}"


def test_two_copies_of_the_same_second_do_not_share_a_working_file(tmp_path, monkeypatch):
    """Ночная копия и копия перед выкладкой могут сойтись в одну секунду.

    Имя копии — это метка времени, и рабочий файл назывался `<имя>.part` без
    ничего своего: две независимые копии писали в один файл, и на месте
    оказывалась их смесь. Проверка на смесь не срабатывает — каждый вызов
    проверяет СВОЙ файл на локальном диске, до переноса на место.
    """
    import shutil

    source = tmp_path / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    conn.close()
    dest = tmp_path / "backups"
    dest.mkdir()
    working: list[str] = []
    real_copyfile = shutil.copyfile

    def spy(src, dst, **kwargs):
        working.append(Path(dst).name)
        return real_copyfile(src, dst, **kwargs)

    monkeypatch.setattr(shutil, "copyfile", spy)
    first = backup_database(source, dest, STAMP)
    second = backup_database(source, dest, STAMP)

    assert first == second, "имя самой копии по-прежнему одна метка времени"
    assert len(set(working)) == 2, f"рабочий файл общий: {working}"
    assert not list(dest.glob("*.part")), "недописанные файлы за собой не оставляем"
    assert verify_backup(first)


def test_unreadable_copy_is_rejected(tmp_path):
    """«Копия», которую никто ни разу не открывал, — это не копия."""
    fake = tmp_path / "teacher-20260820-030000.db"
    fake.write_bytes(b"not a database at all")

    with pytest.raises(BackupBroken):
        verify_backup(fake)


def test_backup_requires_a_provisioned_destination(tmp_path, migrated_template, monkeypatch):
    dest = tmp_path / "remote-mount" / "backups"
    with pytest.raises(FileNotFoundError):
        backup_database(migrated_template, dest, STAMP)
    assert not dest.parent.exists()

    dest.mkdir(parents=True)
    monkeypatch.setenv("TEACHER_BACKUP_MOUNT", str(dest.parent))
    with pytest.raises(OSError, match="не смонтировано"):
        backup_database(migrated_template, dest, STAMP)
    assert not list(dest.iterdir())


def test_copied_pdf_has_a_fresh_unpublished_lease(tmp_path, migrated_template, monkeypatch):
    from contextlib import closing

    from app.deletion import FILE_STAGING_LEASE, erase_pending
    from app.textbooks import store as textbooks
    from conftest import PDF_BYTES

    db_path = tmp_path / "teacher.db"
    copyfile(migrated_template, db_path)
    source = tmp_path / "input.pdf"
    source.write_bytes(PDF_BYTES)
    monkeypatch.setattr(textbooks, "now", lambda: NOW)

    with closing(connect(db_path)) as conn:
        path, pages = textbooks.copy_pdf(
            conn, source, tmp_path / "files", NOW - timedelta(minutes=12), prefix="test",
        )
        lease = conn.execute("SELECT * FROM pending_file_delete WHERE path = ?", (str(path),)).fetchone()
        assert pages == 1
        assert lease["created_at"] == NOW.isoformat()
        assert lease["available_at"] == (NOW + FILE_STAGING_LEASE).isoformat()
        assert erase_pending(conn, NOW) == 0
        assert erase_pending(conn, NOW + FILE_STAGING_LEASE) == 1
    assert not path.exists()


def test_backup_removes_only_abandoned_work(tmp_path, migrated_template):
    source = tmp_path / "teacher.db"
    copyfile(migrated_template, source)
    dest = tmp_path / "backups"
    dest.mkdir()
    staging = tmp_path / ".backup-a1235678"
    staging.mkdir()
    old = STAMP - timedelta(hours=2)
    os.utime(staging, (old.timestamp(), old.timestamp()))
    partial = dest / "teacher-20260820-010000.db.a1b2c3d4.part"
    other = dest / "teacher-20260820-010000.db.notes.part"
    recent = dest / "teacher-20260820-025900.db.a1b2c3d4.part"
    for path in (partial, other, recent):
        path.touch()

    backup_database(source, dest, STAMP)

    assert not staging.exists() and not partial.exists()
    assert other.is_file() and recent.is_file()


def test_backup_diagnostics_detect_dangling_fk_and_stale_external_index(tmp_path, caplog):
    path = tmp_path / "backup.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE schema_migrations (name TEXT);"
            "INSERT INTO schema_migrations VALUES ('001');"
            "CREATE TABLE chapter (id INTEGER PRIMARY KEY, text TEXT);"
            "CREATE VIRTUAL TABLE chapter_fts USING fts5(text, content='chapter', content_rowid='id');"
            "CREATE TABLE topic (chapter_id INTEGER REFERENCES chapter(id));"
            "INSERT INTO chapter VALUES (1, 'source text');"
            "INSERT INTO topic VALUES (2);"
        )
    conn.close()
    assert verify_backup(path) == 1
    assert "внешние ключи" in caplog.text and "chapter_fts" in caplog.text
    with pytest.raises(BackupBroken):
        verify_backup(path, strict=True)


def test_migration_makes_a_copy_before_touching_a_filled_database(tmp_path):
    database = tmp_path / "teacher.db"
    conn = connect(database)
    conn.execute(
        "CREATE TABLE schema_migrations (name TEXT PRIMARY KEY,"
        " applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.executescript((MIGRATIONS / "001_foundation.sql").read_text(encoding="utf-8"))
    conn.execute("INSERT INTO schema_migrations (name) VALUES ('001_foundation.sql')")
    conn.commit()
    add_child(conn, "Миша", grade=5, login="uch35", password="пароль-ученика", now=NOW)

    dest = tmp_path / "backups"
    dest.mkdir()
    fresh = migrate(conn, MIGRATIONS, backup_dir=dest)

    # Список не зашит: он растёт с каждой новой миграцией, а проверяется здесь
    # именно копия, сделанная до первой применяемой.
    expected = sorted(path.name for path in MIGRATIONS.glob("*.sql"))[1:]
    assert fresh == expected
    # Имя страховочной копии начинается с обычной метки времени, и хвост
    # объясняет человеку, что это: без метки такая копия не попадала ни под
    # один глоб уборки и хранила удалённое бессрочно.
    made = list((tmp_path / "backups").glob(f"teacher-*-before-{expected[0][:-4]}.db"))
    assert len(made) == 1
    assert verify_backup(made[0]) == 1
    assert stamp_of(made[0]) is not None, "уборка по сроку видит эту копию"


def test_backup_cli_and_startup_migration_share_the_configured_limit(
    shared_app, settings_env, monkeypatch
):
    from app import clock, main
    from app.backup import _main

    source = settings_env / "teacher.db"
    dest = settings_env / "share"
    dest.mkdir()
    monkeypatch.setenv("TEACHER_BACKUP_DIR", str(dest))
    monkeypatch.setenv("TEACHER_BACKUP_MAX_COPIES", "2")
    monkeypatch.setattr(clock, "now", lambda: STAMP)
    monkeypatch.setattr("sys.argv", ["app.backup", "--keep-days", "0"])
    oldest = backup_database(source, dest, STAMP - timedelta(days=2))
    previous = backup_database(source, dest, STAMP - timedelta(days=1))
    _main()
    regular = dest / "teacher-20260820-030000.db"
    assert set(dest.iterdir()) == {previous, regular}
    assert not oldest.exists()

    local_migrations = settings_env / "migrations"
    local_migrations.mkdir()
    (local_migrations / "999_test.sql").write_text(
        "CREATE TABLE migration_probe (id INTEGER);", encoding="utf-8"
    )
    monkeypatch.setattr(main, "MIGRATIONS", local_migrations)
    monkeypatch.setattr(clock, "now", lambda: STAMP + timedelta(seconds=1))
    main.create_app()

    before = dest / "teacher-20260820-030001-before-999_test.db"
    assert set(dest.iterdir()) == {regular, before}
    assert verify_backup(before) == len(list(MIGRATIONS.glob("*.sql")))
    assert not (settings_env / "backups").exists()


def test_migration_normalises_logins_written_before_it(tmp_path):
    """Старые строки приводит к одному виду миграция, а не `lower()`.

    SQLite складывает регистр только у латиницы — ровно та причина, по которой
    не годился `COLLATE NOCASE`, поэтому migrate() отдаёт SQL ту же функцию,
    которой пользуется код.
    """
    conn = connect(tmp_path / "teacher.db")
    migrate(conn, MIGRATIONS)
    conn.execute(
        "INSERT INTO account (login, password_hash, role, child_id, created_at)"
        " VALUES ('Маша', 'scrypt$нестрашно', 'parent', NULL, '2026-08-19')"
    )
    conn.execute("DELETE FROM schema_migrations WHERE name = '004_login_normalisation.sql'")
    conn.commit()

    migrate(conn, MIGRATIONS)

    assert conn.execute("SELECT login FROM account").fetchone()["login"] == "маша"


def test_failed_migration_leaves_no_half_applied_schema(tmp_path):
    """Миграция из пяти операторов, упавшая на третьем, — схема ниоткуда."""
    broken = tmp_path / "migrations"
    broken.mkdir()
    (broken / "001_ok.sql").write_text("CREATE TABLE a (id INTEGER);", encoding="utf-8")
    (broken / "002_broken.sql").write_text(
        "CREATE TABLE b (id INTEGER);\nCREATE TABLE b (id INTEGER);", encoding="utf-8"
    )
    conn = connect(tmp_path / "t.db")

    with pytest.raises(Exception):
        migrate(conn, broken)

    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    applied = {row["name"] for row in conn.execute("SELECT name FROM schema_migrations")}

    assert "b" not in tables, "половина упавшей миграции осталась в схеме"
    assert applied == {"001_ok.sql"}


def test_failed_migration_retry_preserves_recovery_copies(tmp_path, migrated_template, monkeypatch):
    from app import clock

    source = tmp_path / "teacher.db"
    copyfile(migrated_template, source)
    dest = tmp_path / "backups"
    dest.mkdir()
    healthy = backup_database(source, dest, STAMP - timedelta(days=1))
    pending = tmp_path / "pending"
    pending.mkdir()
    (pending / "999_first.sql").write_text("CREATE TABLE probe (id INTEGER);", encoding="utf-8")
    (pending / "999_second.sql").write_text("SELECT * FROM missing_table;", encoding="utf-8")

    for retry in range(5):
        monkeypatch.setattr(clock, "now", lambda: STAMP + timedelta(seconds=retry))
        conn = connect(source)
        try:
            with pytest.raises(sqlite3.OperationalError, match="missing_table"):
                migrate(conn, pending, backup_dir=dest, backup_max_copies=2)
        finally:
            conn.close()

    assert healthy.is_file()
    assert len(list(dest.glob("teacher-*.db"))) == 3
    assert len(list(dest.glob("*-999_second.db"))) == 1


def test_migration_backups_are_pruned_by_the_same_rule(tmp_path, monkeypatch, capsys):
    """Страховочные копии перед миграциями лежат НЕ в каталоге назначения.

    Ночная уборка ходила только по `TEACHER_BACKUP_DIR` на шаре, а копии перед
    миграциями пишутся рядом с базой, на локальном диске: одинаковый префикс
    двух каталогов не объединяет. При отсутствии новых миграций они хранились
    месяцами, вопреки обещанным родителю двум неделям, и их возраст не был
    виден даже на экране «Система».
    """
    import app.clock
    import app.config
    from app.backup import _main

    data = tmp_path / "data"
    data.mkdir()
    source = data / "teacher.db"
    conn = connect(source)
    migrate(conn, MIGRATIONS)
    conn.close()

    local = data / "backups"
    share = tmp_path / "share"
    local.mkdir()
    share.mkdir()
    for day in (1, 2, 3):
        backup_database(source, local, STAMP.replace(day=day), label="before-014")

    monkeypatch.setattr(app.clock, "now", lambda: STAMP)
    monkeypatch.setattr(
        app.config, "get_settings",
        lambda: type("S", (), {
            "db_path": source, "backup_dir": share, "backup_max_copies": None,
        })(),
    )
    monkeypatch.setattr("sys.argv", ["app.backup", "--keep-days", "7"])
    _main()

    left = sorted(path.name for path in local.glob("teacher-*.db"))
    # Копии от 1–3 августа старше недели от 20-го: остаётся только самая
    # свежая — её не трогают никогда.
    assert left == ["teacher-20260803-030000-before-014.db"]
