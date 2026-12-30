"""Фото и голос: распознавание дома, удаление оригиналов, права родителя.

Проверяется не «работает ли модель», а обещания из docs/data-lifecycle.md:
оригинал не остаётся, запись голоса не хранится никогда, срок хранения
соблюдается, родитель может выгрузить и удалить.
"""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app.errors import Invalid
from app.llm import Reply
from app.vision.store import (
    export_child_data,
    forget_child_media,
    purge_media,
    retention_of,
    set_retention,
    store_upload,
    stored_media,
)
from tests.conftest import confirmation_form

NOW = datetime(2026, 9, 7, 10, 0, tzinfo=UTC)
TODAY = date(2026, 9, 7)
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 200


def test_document_extracts_only_the_beginning_and_cleans_controls(monkeypatch, tmp_path):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app.vision.store import DOCUMENT_TEXT_MAX, read_document

    txt = tmp_path / "exercise.txt"
    txt.write_text("Задача 1.\fРеши 2\x00 + 2.", encoding="utf-8")
    assert read_document(txt) == "Задача 1.\nРеши 2 + 2."

    seen = []

    def pages():
        for i in range(100):
            seen.append(i)
            yield SimpleNamespace(extract_text=lambda: "Правило\f" * DOCUMENT_TEXT_MAX)

    monkeypatch.setattr("app.textbooks.pdf.open_pdf", lambda path: nullcontext(SimpleNamespace(pages=pages())))
    text = read_document(tmp_path / "exercise.pdf")
    assert len(text) == DOCUMENT_TEXT_MAX
    assert text.startswith("Правило\n")
    assert seen == [0]


def test_document_upload_has_its_own_size_limit(monkeypatch, tmp_path):
    from app.vision import store

    monkeypatch.setattr(store, "MAX_DOCUMENT_BYTES", 4)
    monkeypatch.setattr(store, "MAX_AUDIO_BYTES", 2)

    assert store_upload(b"text", "lesson.txt", tmp_path, kind="document").read_bytes() == b"text"
    with pytest.raises(Invalid, match="Файл больше"):
        store_upload(b"large", "lesson.txt", tmp_path, kind="document")


@pytest.mark.parametrize("same_file", [True, False])
def test_legacy_media_is_counted_once_without_hiding_other_files(
    client, conn_factory, accounts, same_file
):
    from app.tutor.store import add_task
    from app.vision.store import add_attachment, media_count

    with conn_factory() as conn:
        task = add_task(conn, 1, "Условие", NOW, source="photo", image_path="photos/old.jpg")
        add_attachment(
            conn, task, kind="image", filename="page.jpg", text="Распознанное условие",
            path="photos/old.jpg" if same_file else "photos/new.jpg", moment=NOW,
        )

        expected = 1 if same_file else 2
        assert media_count(conn, 1) == expected
        assert len(stored_media(conn, 1)) == expected
        assert media_count(conn, 999) == 0
        assert stored_media(conn, 999) == []


@pytest.fixture
def seen_photo(client, conn_factory, accounts, monkeypatch, settings_env, model_stub):
    """Фото распознаётся заглушкой: быстрый набор не ходит к модели."""
    monkeypatch.setattr(
        "app.vision.store.ask",
        lambda *a, **k: Reply("В корзине 24 яблока. Сколько будет три четверти?", "m", 5, 5, 0.0),
    )
    monkeypatch.setattr("app.tutor.store.ask", model_stub(hint="Что известно?", answer="18"))
    return settings_env / "files"


def test_photo_becomes_a_task_and_the_original_is_gone(client, child_login, seen_photo):
    """По умолчанию оригинал удаляется сразу после распознавания."""
    child_login()

    created = client.post(
        "/child/1/ask",
        files={"files": ("task.jpg", JPEG, "image/jpeg")},
        follow_redirects=False,
    )

    assert created.status_code == 303
    page = client.get(created.headers["location"])
    assert "В корзине 24 яблока" in page.text, "распознанный текст показывается сразу"
    assert list((seen_photo / "photos").glob("*")) == [], "оригинал снимка не удалён"


def test_original_is_kept_only_when_the_parent_asked(client, child_login, conn_factory, seen_photo):
    with conn_factory() as conn:
        set_retention(conn, media_days=90, keep_originals=True, moment=NOW)
    child_login()

    client.post(
        "/child/1/ask",
        files={"files": ("task.jpg", JPEG, "image/jpeg")},
        follow_redirects=False,
    )

    assert len(list((seen_photo / "photos").glob("*"))) == 1
    with conn_factory() as conn:
        # Экран «Что хранится» считает по вложениям, а не по `task.image_path`:
        # ту колонку после миграции 011 не пишет никто.
        assert stored_media(conn, 1)[0]["kept"] == 1


def test_unreadable_photo_leaves_nothing_behind(client, child_login, conn_factory, seen_photo, monkeypatch):
    """Модель не смогла прочитать — снимок всё равно не остаётся на диске."""
    monkeypatch.setattr(
        "app.vision.store.ask", lambda *a, **k: Reply("...", "m", 1, 1, 0.0)
    )
    child_login()

    answer = client.post(
        "/child/1/ask", files={"files": ("task.jpg", JPEG, "image/jpeg")}
    )

    assert answer.status_code == 400
    assert list((seen_photo / "photos").glob("*")) == []


def test_voice_recording_is_never_kept(client, child_login, seen_photo, monkeypatch):
    """Запись удаляется всегда — даже когда родитель разрешил хранить снимки."""
    # Подменять надо там, где имя используется: роут импортировал функцию к себе.
    monkeypatch.setattr(
        "app.web.routes_tutor.transcribe",
        lambda path, timeout=None: "Найди три четверти от двадцати",
    )
    child_login()

    created = client.post(
        "/child/1/ask",
        files={"files": ("note.ogg", b"OggS" + b"0" * 100, "audio/ogg")},
        follow_redirects=False,
    )

    assert created.status_code == 303
    assert list((seen_photo / "voice").glob("*")) == [], "запись голоса осталась на диске"


def test_wrong_file_type_is_a_readable_error(client, child_login, seen_photo):
    child_login()

    answer = client.post(
        "/child/1/ask", files={"files": ("virus.exe", b"MZ", "application/octet-stream")}
    )

    assert answer.status_code == 400
    assert "не подходит" in answer.text


def test_heic_photo_is_refused_before_the_model(client, child_login, seen_photo, monkeypatch):
    """HEIC принимался, а модель его не читает: он уходил как `image/jpeg`.

    Ребёнок получал «на фотографии не видно текста» на исправном снимке,
    который сервис сам же принял. Честнее отказать сразу и сказать, что делать.
    """
    def must_not_be_called(*args, **kwargs):
        raise AssertionError("HEIC не должен доходить до модели")

    monkeypatch.setattr("app.vision.store.ask", must_not_be_called)
    child_login()

    answer = client.post(
        "/child/1/ask", files={"files": ("IMG_0001.HEIC", b"\x00\x00\x00\x18ftypheic", "image/heic")}
    )

    assert answer.status_code == 400
    assert "HEIC" in answer.text


def test_upload_name_from_the_browser_cannot_escape_the_folder(settings_env):
    """Имя файла приходит от браузера — путь строится не из него."""
    saved = store_upload(JPEG, "../../../etc/passwd.jpg", settings_env / "files", kind="image")

    assert saved.parent == settings_env / "files" / "photos"
    assert "passwd" not in saved.name


def test_old_photos_are_purged_by_the_retention_setting(client, conn_factory, settings_env, accounts):
    from app.tutor.store import add_task

    root = settings_env / "files"
    saved = store_upload(JPEG, "old.jpg", root, kind="image")
    with conn_factory() as conn:
        set_retention(conn, media_days=30, keep_originals=True, moment=NOW)
        task = add_task(
            conn, 1, "Старая задача", datetime(2026, 1, 1, tzinfo=UTC),
            source="photo", image_path=str(saved),
        )
        conn.execute("UPDATE task SET original_kept = 0 WHERE id = ?", (task,))
        conn.commit()

        assert purge_media(conn, TODAY, NOW) == 1
        assert conn.execute("SELECT image_path FROM task WHERE id = ?", (task,)).fetchone()[0] is None
    assert not saved.exists()


def test_photos_within_the_term_are_left_alone(client, conn_factory, settings_env, accounts):
    from app.tutor.store import add_task

    saved = store_upload(JPEG, "fresh.jpg", settings_env / "files", kind="image")
    with conn_factory() as conn:
        set_retention(conn, media_days=90, keep_originals=True, moment=NOW)
        add_task(conn, 1, "Свежая", NOW, source="photo", image_path=str(saved))

        assert purge_media(conn, TODAY, NOW) == 0
    assert saved.exists()


def test_parent_can_forget_all_photos_at_once(client, parent_login, conn_factory, settings_env, accounts):
    from app.tutor.store import add_task

    saved = store_upload(JPEG, "one.jpg", settings_env / "files", kind="image")
    with conn_factory() as conn:
        add_task(conn, 1, "Задача", NOW, source="photo", image_path=str(saved))
    parent_login()

    path = "/parent/data/1/forget-media"
    client.post(path, data=confirmation_form(client.get(path)), follow_redirects=False)

    assert not saved.exists()
    with conn_factory() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM task WHERE image_path IS NOT NULL"
        ).fetchone()[0] == 0


def test_parent_can_export_everything(client, parent_login, conn_factory, accounts):
    parent_login()

    answer = client.get("/parent/data/1/export")

    assert answer.status_code == 200
    assert "attachment" in answer.headers["content-disposition"]
    assert "ребёнок" in answer.json()


def test_export_preserves_preparation_progress_and_override_teacher(
    client, parent_login, conn_factory,
):
    from app.profile.store import add_child, add_subject, add_teacher
    from app.schedule.store import add_lesson, add_mark
    from app.textbooks.store import add_chapter, add_textbook
    from app.tutor.preparation import review_chapter, save_preparation

    parent_login()
    with conn_factory() as conn:
        child_two = add_child(conn, "Лида", 4, login="lida", password="пароль", now=NOW)
        teacher = add_teacher(conn, "Мария Ивановна")
        for child in (1, child_two):
            subject = add_subject(conn, child, "Математика", 2026)
            chapter = add_chapter(conn, add_textbook(conn, subject, "Учебник"), "Дроби")
            mark = add_mark(conn, child, TODAY, "test", moment=NOW)
            plan = save_preparation(conn, child, mark, subject, [chapter], NOW)
            review_chapter(conn, child, mark, chapter, NOW)
            if child == 1:
                add_lesson(conn, child, TODAY, new_subject_id=subject, new_lesson_no=1, new_teacher_id=teacher)
                expected_plan, expected_chapter = plan, chapter

    payload = client.get("/parent/data/1/export").json()
    assert [row["id"] for row in payload["подготовка_к_контрольным"]] == [expected_plan]
    assert payload["главы_в_подготовке"] == [{
        "preparation_id": expected_plan, "chapter_id": expected_chapter,
        "reviewed_at": NOW.isoformat(),
    }]
    assert [row["id"] for row in payload["учителя"]] == [teacher]
    assert client.get(f"/parent/data/{child_two}/export").json()["учителя"] == []


def test_stale_media_confirmation_leaves_new_files_in_place(
    client, parent_login, conn_factory, settings_env
):
    from app.tutor.store import add_task

    parent_login()
    root = settings_env / "files"
    first = store_upload(JPEG, "one.jpg", root, kind="image")
    second = store_upload(JPEG, "two.jpg", root, kind="image")
    with conn_factory() as conn:
        add_task(conn, 1, "Первая задача", NOW, source="photo", image_path=str(first))
    path = "/parent/data/1/forget-media"
    confirmation = confirmation_form(client.get(path))
    with conn_factory() as conn:
        add_task(conn, 1, "Вторая задача", NOW, source="photo", image_path=str(second))

    stale = client.post(path, data=confirmation, follow_redirects=False)
    assert stale.status_code == 409
    assert "Будет стёрто файлов: 2" in stale.text
    assert first.exists() and second.exists()
    confirmed = client.post(path, data=confirmation_form(stale), follow_redirects=False)
    assert confirmed.status_code == 303
    assert not first.exists() and not second.exists()


def test_partial_local_upload_is_recoverable(conn_factory, tmp_path, monkeypatch):
    from app.deletion import erase_pending, pending_erasures

    write_bytes = Path.write_bytes
    def partial_write(path, data):
        write_bytes(path, data[:4])
        raise OSError("запись прервалась")

    def blocked_unlink(*args, **kwargs):
        raise PermissionError()

    with conn_factory() as conn:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "write_bytes", partial_write)
            patch.setattr(Path, "unlink", blocked_unlink)
            with pytest.raises(OSError, match="запись прервалась"):
                store_upload(b"recording", "note.wav", tmp_path, kind="audio", conn=conn, moment=NOW)
        path = next((tmp_path / "voice").iterdir())
        assert path.read_bytes() == b"reco"
        assert pending_erasures(conn) == 1
        assert erase_pending(conn, NOW) == 1
        assert not path.exists()


def test_orphaned_staging_is_reaped_after_the_upload_window(conn_factory, tmp_path):
    from app.deletion import erase_pending

    with conn_factory() as conn:
        path = store_upload(b"recording", "note.wav", tmp_path, kind="audio", conn=conn, moment=NOW)
        assert erase_pending(conn, NOW + timedelta(minutes=4)) == 0
        assert path.is_file()
        assert erase_pending(conn, NOW + timedelta(days=1)) == 1
        assert not path.exists()


def test_late_cleanup_acknowledgement_has_no_effect_on_new_job(
    conn_factory, tmp_path, monkeypatch
):
    from app import health
    from app.deletion import _remember_to_erase, erase_pending

    first, second = tmp_path / "first", tmp_path / "second"
    first.touch()
    second.touch()

    def complete_elsewhere(_name, work, _fallback):
        erased = work()
        with conn_factory() as other, other:
            other.execute("DELETE FROM pending_file_delete WHERE path = ?", (str(first),))
            _remember_to_erase(other, [str(second)], NOW)
        return erased

    with conn_factory() as conn:
        with conn:
            _remember_to_erase(conn, [str(first)], NOW)
        monkeypatch.setattr(health, "with_deadline", complete_elsewhere)
        assert erase_pending(conn, NOW) == 0
        assert conn.execute("SELECT path FROM pending_file_delete").fetchone()[0] == str(second)
    assert not first.exists() and second.exists()


def test_untried_files_pass_the_failed_batch(conn_factory, tmp_path, monkeypatch):
    from app.deletion import _remember_to_erase, erase_pending

    stuck, good = tmp_path / "stuck", tmp_path / "good"
    stuck.touch()
    good.touch()
    unlink = Path.unlink

    def stubborn(path, *args, **kwargs):
        if path == stuck:
            raise PermissionError()
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", stubborn)
    with conn_factory() as conn:
        with conn:
            _remember_to_erase(conn, [str(stuck), str(good)], NOW)
        assert erase_pending(conn, NOW, limit=1) == 0
        assert erase_pending(conn, NOW, limit=1) == 1
    assert stuck.exists() and not good.exists()


def test_timed_out_file_batch_records_progress_and_stops_before_next_job(
    conn_factory, tmp_path, monkeypatch,
):
    from threading import Event

    from app import health
    from app.deletion import _remember_to_erase, erase_pending

    slow_started = Event()
    release = Event()
    paths = [tmp_path / name for name in ("first", "slow", "last")]
    for path in paths:
        path.touch()
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == paths[1]:
            slow_started.set()
            release.wait(5)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(health, "SHARE_TIMEOUT", 0.1)
    monkeypatch.setattr(Path, "unlink", unlink)
    try:
        with conn_factory() as conn:
            with conn:
                _remember_to_erase(conn, [str(path) for path in paths], NOW)
            assert erase_pending(conn, NOW) == 1
            assert slow_started.is_set()
            assert erase_pending(conn, NOW) == 0
            assert [
                (row["path"], row["attempts"])
                for row in conn.execute("SELECT path, attempts FROM pending_file_delete ORDER BY id")
            ] == [(str(paths[1]), 1), (str(paths[2]), 0)]
    finally:
        release.set()
        with health._probes_lock:
            running = health._probes_in_flight.get("delete-files")
        if running is not None:
            running[0].join(1)
    assert paths[2].exists()


def test_nightly_drain_crosses_batch_boundary_even_with_a_failed_file(
    conn_factory, tmp_path, monkeypatch,
):
    from app.deletion import _remember_to_erase, drain_pending, pending_erasures

    stuck = tmp_path / "failed"
    stuck.touch()
    paths = [tmp_path / f"expired-{index}" for index in range(201)]
    for path in paths:
        path.touch()
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == stuck:
            raise PermissionError()
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    with conn_factory() as conn:
        with conn:
            _remember_to_erase(conn, [str(path) for path in (stuck, *paths)], NOW)
        assert drain_pending(conn, NOW, budget=3) == len(paths)
        assert pending_erasures(conn) == 1
    assert stuck.is_file() and not any(path.exists() for path in paths)


def test_vacuum_finishes_by_truncating_the_wal(tmp_path):
    from contextlib import closing

    from app.db import connect
    from app.vision.store import compact

    path = tmp_path / "teacher.db"
    with closing(connect(path)) as conn:
        conn.executescript(
            "CREATE TABLE data (value TEXT);"
            "INSERT INTO data VALUES ('removed private text');"
            "DELETE FROM data;"
        )
        wal = path.with_suffix(".db-wal")
        assert wal.stat().st_size > 0
        compact(conn)
        assert wal.stat().st_size == 0


def test_export_contains_the_whole_contour(client, conn_factory, accounts):
    with conn_factory() as conn:
        payload = export_child_data(conn, 1)

    assert set(payload) >= {"ребёнок", "задачи", "разборы", "реплики", "расписание"}


def test_data_screen_tells_about_backups_honestly(client, parent_login):
    """Про две недели в копиях родителю говорится прямо, а не задним числом."""
    parent_login()

    page = client.get("/parent/data/1")

    assert page.status_code == 200
    assert "резервных копиях" in page.text


def test_retention_bounds_are_checked(client, conn_factory, accounts):
    with conn_factory() as conn:
        with pytest.raises(Invalid):
            set_retention(conn, media_days=0, keep_originals=False, moment=NOW)
        assert retention_of(conn).media_days == 90, "негодное значение не сохранилось"


def test_child_cannot_reach_the_data_screen(client, child_login):
    child_login()

    assert client.get("/parent/data/1").status_code == 403
    assert client.get("/parent/data/1/export").status_code == 403


@pytest.mark.integration
def test_real_photo_recognition(client, child_login, conn_factory):
    """Живая проверка распознавания текста задачи локальной моделью."""
    from pathlib import Path

    sample = Path(__file__).parent / "data" / "task.png"
    if not sample.exists():
        pytest.skip("нет тестовой картинки tests/data/task.png")

    child_login()
    created = client.post(
        "/child/1/ask",
        files={"files": ("task.png", sample.read_bytes(), "image/png")},
        follow_redirects=False,
    )

    assert created.status_code == 303
    with conn_factory() as conn:
        text = conn.execute(
            "SELECT text FROM task ORDER BY id DESC LIMIT 1"
        ).fetchone()["text"]
    assert "яблок" in text.lower()


def test_voice_request_carries_the_required_model_field(monkeypatch, tmp_path):
    """Сервис распознавания требует поле `model` — без него 422.

    На живом это выглядело как «не получилось разобрать запись», то есть как
    сетевая ошибка, хотя канал работал (2026-09-07).
    """
    from app.vision import store

    sent = {}

    class FakeResponse:
        def read(self):
            return rb'{"text": "\u0437\u0430\u0434\u0430\u0447\u0430"}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        sent["body"] = request.data
        return FakeResponse()

    monkeypatch.setenv("GATEWAY_KEY_TEACHER", "gw-test")
    monkeypatch.setenv("LLM_GATEWAY_URL", "http://teacher-gateway.invalid/v1")
    monkeypatch.setattr(store.urllib.request, "urlopen", fake_urlopen)
    recording = tmp_path / "note.wav"
    recording.write_bytes(b"RIFF0000WAVE")

    assert store.transcribe(recording) == "задача"
    assert b'name="model"' in sent["body"]
    assert store.WHISPER_MODEL.encode() in sent["body"]
    assert b'name="language"' in sent["body"]


def test_voice_goes_through_gateway_with_teacher_key(monkeypatch, tmp_path):
    """Запись отправляется на маршрут диктовки с ключом шлюза."""
    from app.vision import store

    sent = {}

    class FakeResponse:
        def read(self):
            return b'{"text": "ok"}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        sent["request"] = request
        return FakeResponse()

    monkeypatch.setenv("GATEWAY_KEY_TEACHER", "gw-test")
    monkeypatch.setenv("LLM_GATEWAY_URL", "http://teacher-gateway.invalid:4000/v1/")
    monkeypatch.setattr(store.urllib.request, "urlopen", fake_urlopen)
    recording = tmp_path / "note.wav"
    recording.write_bytes(b"RIFF0000WAVE")

    assert store.transcribe(recording) == "ok"
    assert sent["request"].full_url == "http://teacher-gateway.invalid:4000/speech/lite/transcriptions"
    assert sent["request"].get_header("Authorization") == "Bearer gw-test"


def test_voice_rejects_missing_key_before_reading_or_sending_audio(monkeypatch, tmp_path):
    from app.vision.store import transcribe

    monkeypatch.delenv("GATEWAY_KEY_TEACHER", raising=False)
    with pytest.raises(Invalid, match="Служба диктовки не настроена"):
        transcribe(tmp_path / "not-read.wav")


@pytest.mark.parametrize("answer", [b'["text"]', b'"ok"', b'{"text": 5}', b'\xff'])
def test_voice_answer_that_is_not_a_text_object_is_a_clear_refusal(
    monkeypatch, tmp_path, answer
):
    """Валидный JSON — ещё не ответ службы.

    Заглушка прокси или сменившийся контракт дают массив или строку, и
    `payload.get` падал мимо перехвата: ребёнок видел 500 вместо фразы.
    """
    from app.vision import store

    class FakeResponse:
        def read(self):
            return answer

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setenv("GATEWAY_KEY_TEACHER", "gw-test")
    monkeypatch.setenv("LLM_GATEWAY_URL", "http://teacher-gateway.invalid/v1")
    monkeypatch.setattr(store.urllib.request, "urlopen", lambda request, timeout=None: FakeResponse())
    recording = tmp_path / "note.wav"
    recording.write_bytes(b"RIFF0000WAVE")

    with pytest.raises(Invalid, match="Не получилось разобрать запись"):
        store.transcribe(recording)


def test_photo_is_read_by_the_local_role_of_the_gateway(conn_factory, monkeypatch, tmp_path):
    """Снимок задачи читает `local-vision`, а не облачный `vision`.

    С 2026-09-18 по 2026-09-29 фото уходили в `vision`, за которым на шлюзе
    стоит Gemini, — при обещании «снимок не покидает дом» и без согласия
    родителя и обрезки из docs/data-lifecycle.md. Имя роли шлюза проверяется в
    самом запросе: карта ролей в app/llm.py его не гарантирует, пока фото
    зовёт не ту роль экрана.

    Потолок ответа выше общего: локальная модель тратит его и на размышления,
    и при 400 токенах условие из шести строк обрывалось на середине (замер на
    живом шлюзе 2026-09-29: ~700 токенов на такую задачу).
    """
    from app import llm
    from app.vision import store

    sent = {}

    class FakeResponse:
        def read(self):
            return json.dumps({
                "choices": [{"message": {"content": "В корзине 38 яблок."}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        sent["payload"] = json.loads(request.data)
        return FakeResponse()

    monkeypatch.setenv(llm.KEY_ENV, "gw-test")
    monkeypatch.setenv("LLM_GATEWAY_URL", "http://teacher-gateway.invalid/v1")
    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    photo = tmp_path / "task.jpg"
    photo.write_bytes(JPEG)

    with conn_factory() as conn:
        assert store.read_task_from_photo(conn, photo) == "В корзине 38 яблок."

    assert sent["payload"]["model"] == "local-vision"
    assert sent["payload"]["max_tokens"] > llm.MAX_TOKENS


def test_several_attachments_of_different_kinds_make_one_task(
    client, child_login, seen_photo, monkeypatch, tmp_path
):
    """Фото, документ и текст — про одну задачу, а не про три.

    Раньше вложение было одно (`task.image_path`), и приходилось выбирать, что
    из принесённого «настоящее»: страница учебника, снимок тетради или
    присланный файл.
    """
    monkeypatch.setattr(
        "app.web.routes_tutor.transcribe",
        lambda path, timeout=None: "и ещё продиктовал условие",
    )
    child_login()

    created = client.post(
        "/child/1/ask",
        data={"text": "Не понял вот это"},
        files=[
            ("files", ("task.jpg", JPEG, "image/jpeg")),
            ("files", ("note.txt", "Дано: 24 яблока".encode(), "text/plain")),
            ("files", ("zapis.ogg", b"OggS" + b"0" * 50, "audio/ogg")),
        ],
        follow_redirects=False,
    )

    assert created.status_code == 303
    page = client.get(created.headers["location"]).text
    assert "Не понял вот это" in page
    assert "В корзине 24 яблока" in page, "текст с фотографии"
    assert "Дано: 24 яблока" in page, "текст документа"
    assert "продиктовал условие" in page, "расшифровка записи"


def test_attachments_are_listed_and_survive_deleted_originals(
    client, child_login, conn_factory, seen_photo
):
    """Файл удаляется, распознанный текст остаётся — разбор идёт по тексту."""
    child_login()
    client.post(
        "/child/1/ask",
        files=[("files", ("task.jpg", JPEG, "image/jpeg"))],
        follow_redirects=False,
    )

    with conn_factory() as conn:
        rows = list(conn.execute("SELECT kind, filename, path, text FROM attachment"))

    assert [row["kind"] for row in rows] == ["image"]
    assert rows[0]["filename"] == "task.jpg"
    assert rows[0]["path"] is None, "оригинал удалён"
    assert "24 яблока" in rows[0]["text"]


def test_document_without_text_is_refused_with_a_reason(client, child_login, seen_photo):
    """Скан в PDF — не текст: честный отказ вместо пустого вложения."""
    child_login()

    answer = client.post(
        "/child/1/ask", files=[("files", ("scan.pdf", b"%PDF-1.4 no text here", "application/pdf"))]
    )

    assert answer.status_code == 400
    assert "не читается" in answer.text or "скан" in answer.text


def test_a_task_with_text_and_a_photo_is_visible_on_the_data_screen(
    client, parent_login, child_login, seen_photo
):
    """Экран считал по `task.image_path`, а её после миграции 011 не пишет никто.

    Из-за этого «снимков» было ноль всегда, задача «текст + фото» в таблице не
    показывалась вовсе (её `source` был тогда 'text'), а колонка «Оригинал»
    всегда объявляла файл удалённым.
    """
    child_login()
    client.post(
        "/child/1/ask",
        data={"text": "Не понял вот это"},
        files=[("files", ("task.jpg", JPEG, "image/jpeg"))],
        follow_redirects=False,
    )

    parent_login()
    page = client.get("/parent/data/1").text

    assert "В корзине 24 яблока" in page, "вложение видно родителю"
    assert ">1<" in page.split("снимков и записей")[0][-40:], "счётчик считает вложения"


def test_deleting_a_child_takes_the_files_off_the_share(
    client, conn_factory, settings_env, accounts
):
    """Каскад уносил строки, а снимки тетрадей оставались на шаре навсегда.

    Найти их потом было нечем: `purge_media` и `forget_child_media` ходят по
    строкам, которых больше нет.
    """
    from app.deletion import delete_record
    from app.tutor.store import add_task
    from app.vision.store import add_attachment

    kept = store_upload(JPEG, "one.jpg", settings_env / "files", kind="image")
    book_file = settings_env / "files" / "textbooks" / "1.pdf"
    book_file.parent.mkdir(parents=True, exist_ok=True)
    book_file.write_bytes(b"%PDF-1.4")

    with conn_factory() as conn:
        from app.profile.store import add_subject
        from app.textbooks.store import add_textbook

        task = add_task(conn, 1, "Задача", NOW)
        add_attachment(
            conn, task, kind="image", filename="one.jpg", text="текст",
            path=str(kept), moment=NOW,
        )
        book = add_textbook(conn, add_subject(conn, 1, "Математика", 2026), "Математика 5")
        conn.execute("UPDATE textbook SET file_path = ? WHERE id = ?", (str(book_file), book))
        conn.commit()

        delete_record(conn, "child", 1, NOW)

    assert not kept.exists(), "снимок тетради остался на шаре"
    assert not book_file.exists(), "PDF книги остался на шаре"


def test_the_confirmation_screen_names_what_really_disappears(
    client, parent_login, conn_factory, accounts
):
    """«Предметов: 5» и молчание про историю занятий — не то, что теряет родитель."""
    from app.tutor.store import add_task, start_session

    with conn_factory() as conn:
        task = add_task(conn, 1, "Задача", NOW)
        start_session(conn, 1, task, NOW)

    parent_login()
    page = client.get("/parent/delete/child/1").text

    assert "разборов с помощником: 1" in page


def test_a_single_session_can_be_deleted_with_its_snapshot(
    client, parent_login, conn_factory, settings_env, accounts
):
    """Ребёнок снял не ту страницу — убрать надо её, а не всю историю."""
    from app.deletion import delete_record
    from app.tutor.store import add_task, start_session
    from app.vision.store import add_attachment

    kept = store_upload(JPEG, "wrong-page.jpg", settings_env / "files", kind="image")
    with conn_factory() as conn:
        first = add_task(conn, 1, "Не та страница", NOW)
        with conn:
            add_attachment(
                conn, first, kind="image", filename="wrong-page.jpg", text="чужая фамилия",
                path=str(kept), moment=NOW,
            )
        doomed = start_session(conn, 1, first, NOW)
        second = add_task(conn, 1, "Обычная задача", NOW)
        start_session(conn, 1, second, NOW)

        delete_record(conn, "session", doomed, NOW)

        left = [row["text"] for row in conn.execute("SELECT text FROM task")]
        attachments = conn.execute("SELECT COUNT(*) FROM attachment").fetchone()[0]

    assert left == ["Обычная задача"], "остальная история на месте"
    assert attachments == 0
    assert not kept.exists(), "снимок удалённого разбора остался на шаре"


def test_retention_applies_to_kept_originals_too(client, child_login, conn_factory, seen_photo):
    """Уборка выбирала только `original_kept = 0` — то есть уже удалённое.

    При выключенном сохранении оригинал стирался сразу, при включённом лежал
    вечно: обещанные родителю 90 дней не участвовали в новом пути загрузки.
    """
    with conn_factory() as conn:
        set_retention(conn, media_days=1, keep_originals=True, moment=NOW)
    child_login()
    client.post(
        "/child/1/ask", files={"files": ("task.jpg", JPEG, "image/jpeg")}, follow_redirects=False
    )

    kept = list((seen_photo / "photos").glob("*"))
    assert kept, "родитель просил сохранить оригинал"

    with conn_factory() as conn:
        # Состариваем вложение на неделю и запускаем штатную уборку.
        conn.execute("UPDATE attachment SET created_at = '2026-08-01T10:00:00'")
        conn.commit()
        assert purge_media(conn, TODAY, NOW) == 1

    assert list((seen_photo / "photos").glob("*")) == []


def test_a_bad_file_in_the_batch_leaves_nothing_behind(
    client, child_login, conn_factory, seen_photo
):
    """Каждое вложение переезжало в хранилище ещё до проверки остальных.

    Воспроизведено: корректный файл и неподдерживаемый `.exe` — ответ 400,
    задач и вложений в базе нет, а первый файл остаётся на шаре. Штатная уборка
    ходит по строкам и таких файлов не видит.
    """
    with conn_factory() as conn:
        set_retention(conn, media_days=90, keep_originals=True, moment=NOW)
    child_login()

    refused = client.post(
        "/child/1/ask",
        files=[
            ("files", ("task.jpg", JPEG, "image/jpeg")),
            ("files", ("virus.exe", b"MZ", "application/octet-stream")),
        ],
    )

    assert refused.status_code == 400
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM attachment").fetchone()[0] == 0
    assert list((seen_photo / "photos").glob("*")) == [], "файл остался на шаре без строки"


def test_a_move_that_fails_midway_leaves_nothing_behind(
    client, child_login, conn_factory, seen_photo, settings_env, monkeypatch
):
    """Переезд оригиналов стоял вне отката: упавший на втором файле бросал первый.

    Первый снимок уже лежал на шаре, строк вложений ещё не было, и очередь
    стирания о нём не знала — файл без единой ссылки, которого не видит уборка.
    Задача при этом оставалась черновиком без вложений.
    """
    import app.web.routes_tutor as routes

    real, calls = routes.keep_original, []

    def second_one_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("база отвалилась посреди пакета")
        return real(*args, **kwargs)

    monkeypatch.setattr(routes, "keep_original", second_one_fails)
    with conn_factory() as conn:
        set_retention(conn, media_days=90, keep_originals=True, moment=NOW)
    child_login()

    with pytest.raises(sqlite3.OperationalError):
        client.post(
            "/child/1/ask",
            files=[
                ("files", ("first.jpg", JPEG, "image/jpeg")),
                ("files", ("second.jpg", JPEG, "image/jpeg")),
            ],
        )

    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 0
    assert list((seen_photo / "photos").glob("*")) == [], "первый оригинал остался на шаре"
    assert list((settings_env / "incoming" / "photos").glob("*")) == [], (
        "второй остался во временном каталоге"
    )


def test_too_many_attachments_are_refused_before_any_recognition(
    client, child_login, seen_photo
):
    """Пять файлов — это до полутора минут распознавания каждый.

    Ответ формы обрывался раньше серверной работы, и повтор запускал всё снова.
    """
    child_login()

    refused = client.post(
        "/child/1/ask",
        files=[("files", (f"p{number}.jpg", JPEG, "image/jpeg")) for number in range(6)],
    )

    assert refused.status_code == 400
    assert "не больше 5 файлов" in refused.text


def test_export_carries_the_records_its_rows_point_at(client, conn_factory, accounts):
    """Выгрузка отдавала числовые ссылки в пустоту.

    Главы, темы, учителя и события в файл не попадали вовсе: «выгрузить всё» на
    деле означало «выгрузить таблицы с колонкой child_id».
    """
    from app.profile.store import add_subject, add_teacher, update_subject
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        teacher = add_teacher(conn, "Пашкова Анна Ивановна")
        subject = add_subject(conn, 1, "Математика", 2026)
        update_subject(conn, subject, "Математика", 2026, teacher)
        add_chapter(conn, add_textbook(conn, subject, "Математика 5"), "Обыкновенные дроби")
        conn.execute(
            "INSERT INTO event (child_id, type, payload, created_at)"
            " VALUES (1, 'login', '{}', ?)",
            (NOW.isoformat(),),
        )
        conn.commit()
        payload = export_child_data(conn, 1)

    assert [row["title"] for row in payload["главы"]] == ["Обыкновенные дроби"]
    assert [row["full_name"] for row in payload["учителя"]] == ["Пашкова Анна Ивановна"]
    assert len(payload["события"]) == 1
    # Файлы в JSON не влезают, и об этом сказано прямо, а не умолчано.
    assert "пояснение" in payload["файлы"]


def test_a_file_that_will_not_erase_stays_in_the_queue(
    client, child_login, conn_factory, seen_photo, monkeypatch
):
    """Массовая уборка звала `unlink` напрямую, мимо очереди и мимо дедлайна.

    Один недоступный файл (нет прав, отвалилась шара) прерывал очистку
    остальных, а в ночной команде — ещё и не давал дойти до разбора очереди.
    Веб-кнопка «Удалить все снимки» отвечала пятисоткой или висела на CIFS.
    """
    from pathlib import Path

    from app.deletion import pending_erasures

    real = Path.unlink

    def stubborn(self, missing_ok=False):
        if self.suffix == ".jpg":
            raise PermissionError("шара отвалилась")
        return real(self, missing_ok=missing_ok)

    with conn_factory() as conn:
        set_retention(conn, media_days=90, keep_originals=True, moment=NOW)
    child_login()
    client.post(
        "/child/1/ask",
        files={"files": ("task.jpg", JPEG, "image/jpeg")},
        follow_redirects=False,
    )
    assert len(list((seen_photo / "photos").glob("*"))) == 1

    monkeypatch.setattr(Path, "unlink", stubborn)

    with conn_factory() as conn:
        assert forget_child_media(conn, 1, NOW) == 1
        # Файл не стёрся, но и не потерялся: путь лежит в очереди, и его
        # подберёт следующая уборка.
        assert pending_erasures(conn) == 1
        # А строки уже вычищены — экран не обещает того, чего нет.
        assert conn.execute(
            "SELECT COUNT(*) FROM attachment WHERE path IS NOT NULL"
        ).fetchone()[0] == 0


def test_a_file_that_appears_later_is_still_erased(client, conn_factory, settings_env):
    """Отсутствие файла — не доказательство того, что он стёрт.

    Перенос оригинала на шару ограничен дедлайном, но дедлайн прекращает
    ожидание, а не работу потока: тот дописывает файл ПОСЛЕ того, как очередь
    его не нашла. `unlink(missing_ok=True)` считал это успехом, задание
    исчезало, и оригинал появлялся на шаре без единой ссылки на себя.
    """
    from datetime import timedelta

    from app.deletion import (
        FILE_MAY_APPEAR,
        _remember_to_erase,
        erase_pending,
        pending_erasures,
    )

    late = settings_env / "files" / "opozdavshiy.jpg"
    with conn_factory() as conn:
        with conn:
            _remember_to_erase(conn, [str(late)], NOW)

        # Первый проход: файла ещё нет — задание остаётся.
        assert erase_pending(conn, NOW) == 0
        assert pending_erasures(conn) == 1

        # Поток закончил копирование уже после этого.
        late.write_bytes(JPEG)

        assert erase_pending(conn, NOW) == 1
        assert pending_erasures(conn) == 0
        assert not late.exists()

        # Ждать вечно тоже нельзя: через срок отсутствие файла закрывает
        # задание — иначе очередь копила бы задания на файлы, которых не будет.
        with conn:
            _remember_to_erase(conn, [str(settings_env / "files" / "net.jpg")], NOW)
        assert erase_pending(conn, NOW + FILE_MAY_APPEAR + timedelta(minutes=1)) == 1


def test_pending_queue_reports_count_files_waiting_for_a_later_retry(
    client, parent_login, conn_factory, settings_env, monkeypatch, capsys,
):
    import sys
    from datetime import timedelta

    from app import media
    from app.deletion import pending_erasures

    retry = NOW + timedelta(hours=1)
    with conn_factory() as conn, conn:
        conn.execute(
            "INSERT INTO pending_file_delete (path, created_at, available_at) VALUES (?, ?, ?)",
            (str(settings_env / "files" / "late.jpg"), NOW.isoformat(), retry.isoformat()),
        )
        assert pending_erasures(conn, NOW) == 0
        assert pending_erasures(conn, retry) == 1
        assert pending_erasures(conn) == 1

    monkeypatch.setattr("app.web.routes_parent.now", lambda: NOW)
    parent_login()
    assert "1 файл ждёт" in client.get("/parent/system").text
    monkeypatch.setattr(sys, "argv", ["app.media", "--purge"])
    monkeypatch.setattr("app.clock.now", lambda tz=NOW.tzinfo: NOW.astimezone(tz))
    media._main()
    assert "дочищено файлов из очереди: 0, осталось: 1" in capsys.readouterr().out


def test_bulk_erasure_keeps_the_path_when_the_queue_fails(
    client, child_login, conn_factory, seen_photo, monkeypatch
):
    """Ссылки и очередь — одной транзакцией, а не двумя записями подряд.

    `purge_media` и `forget_child_media` сначала обнуляли пути и делали
    `commit`, а очередь заполняли следующим действием. Остановка процесса или
    ошибка базы в этом промежутке оставляла файл на диске, `attachment.path =
    NULL` и пустую очередь — пути, по которому файл можно найти, не было уже
    нигде.
    """
    from app.deletion import pending_erasures

    with conn_factory() as conn:
        set_retention(conn, media_days=90, keep_originals=True, moment=NOW)
    child_login()
    client.post(
        "/child/1/ask",
        files={"files": ("task.jpg", JPEG, "image/jpeg")},
        follow_redirects=False,
    )

    def refuse(conn, paths, moment):
        raise sqlite3.OperationalError("база отвалилась между двумя записями")

    monkeypatch.setattr("app.deletion._remember_to_erase", refuse)

    with conn_factory() as conn:
        with pytest.raises(sqlite3.OperationalError):
            forget_child_media(conn, 1, NOW)

        # Сохранился ИСХОДНЫЙ путь: файл по-прежнему находится по строке.
        kept = conn.execute(
            "SELECT path FROM attachment WHERE path IS NOT NULL"
        ).fetchall()
        assert len(kept) == 1
        assert pending_erasures(conn) == 0
    assert Path(kept[0]["path"]).exists()


def test_the_batch_budget_limits_each_wait(
    client, child_login, seen_photo, monkeypatch, conn_factory
):
    """Предел пакета проверялся ДО файла и не ограничивал его ожидание.

    Два распознавания по 179 секунд проходили проверку «осталось ли время» и
    давали суммарные 358 — больше и предела в 240, и Apache с его 300.
    """
    from app.web.routes_tutor import MAX_ATTACHMENTS_SECONDS

    waits: list[float] = []

    def timed(path, timeout=None):
        waits.append(timeout)
        return "продиктованное условие"

    ticks = iter([0.0, 0.0, 179.0])
    monkeypatch.setattr("app.web.routes_tutor.monotonic", lambda: next(ticks, 358.0))
    monkeypatch.setattr("app.web.routes_tutor.transcribe", timed)

    child_login()
    created = client.post(
        "/child/1/ask",
        files=[
            ("files", ("odin.ogg", b"opus0" * 40, "audio/ogg")),
            ("files", ("dva.ogg", b"opus0" * 40, "audio/ogg")),
        ],
        follow_redirects=False,
    )

    assert created.status_code == 303
    assert waits == [MAX_ATTACHMENTS_SECONDS, MAX_ATTACHMENTS_SECONDS - 179]


def test_the_batch_refuses_the_file_it_cannot_finish(
    client, child_login, seen_photo, monkeypatch
):
    """Кончилось время — честный отказ, а не оборванное соединение."""
    monkeypatch.setattr(
        "app.web.routes_tutor.transcribe", lambda path, timeout=None: "условие"
    )
    ticks = iter([0.0, 0.0, 179.0, 400.0])
    monkeypatch.setattr("app.web.routes_tutor.monotonic", lambda: next(ticks, 400.0))

    child_login()
    refused = client.post(
        "/child/1/ask",
        files=[
            ("files", ("odin.ogg", b"opus0" * 40, "audio/ogg")),
            ("files", ("dva.ogg", b"opus0" * 40, "audio/ogg")),
            ("files", ("tri.ogg", b"opus0" * 40, "audio/ogg")),
        ],
        follow_redirects=False,
    )

    assert refused.status_code == 400
    assert "слишком много времени" in refused.text


# --- находки авто-ревью 2026-09-19 ------------------------------------------


def test_a_huge_attachment_is_not_read_into_memory_whole():
    """Размер проверялся ПОСЛЕ того, как файл целиком оказался в памяти.

    `file.file.read()` затягивал в память всё присланное, каким бы оно ни было:
    предела на размер тела запроса нет ни у Apache, ни у сервера, а на хосте
    свободен примерно гигабайт. Считать байты надо на лету и обрывать чтение —
    так уже читается приложенный учебник.
    """
    from app.web.routes_tutor import _read_within

    budget = 2 * 1024 * 1024

    class Endless:
        """Восьмимегабайтный файл, который не собирают в памяти целиком."""

        def __init__(self):
            self.left = 8 * 1024 * 1024
            self.handed = 0

        def read(self, size=-1):
            portion = self.left if size is None or size < 0 else min(size, self.left)
            self.left -= portion
            self.handed += portion
            return b"0" * portion

    class Upload:
        filename = "ogromnoe.jpg"

        def __init__(self):
            self.file = Endless()

    upload = Upload()
    with pytest.raises(Invalid, match="тяжелее"):
        _read_within(upload, budget)

    assert upload.file.handed <= budget + (1 << 20), (
        f"в память ушло {upload.file.handed} байт при бюджете {budget}"
    )
    assert upload.file.left > 0, "чтение оборвано, а не дочитано до конца"


def test_a_photo_with_a_note_is_still_a_photo(client, child_login, seen_photo, conn_factory):
    """Смешанный ввод записывался как текстовый, и статистика фото занижалась.

    Условие собрано в том числе из распознанного снимка, но источником задачи
    объявлялся набранный текст: «сфотографировал и дописал пояснение» попадало
    в `source = 'text'` наравне с задачей, набранной руками.
    """
    child_login()
    client.post(
        "/child/1/ask",
        data={"text": "Не понял вот это"},
        files=[("files", ("task.jpg", JPEG, "image/jpeg"))],
        follow_redirects=False,
    )

    with conn_factory() as conn:
        row = conn.execute(
            "SELECT source, text FROM task ORDER BY id DESC LIMIT 1"
        ).fetchone()

    assert row["source"] == "photo"
    assert "Не понял вот это" in row["text"], "набранное тоже осталось в условии"
    assert "В корзине 24 яблока" in row["text"]
