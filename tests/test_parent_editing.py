"""Правка и удаление записей. Раздел раньше умел только добавлять.

Опечатка в имени, неверный класс, не тот учитель у предмета, задвоенный учебник
чинились только SQL по ssh — а перевод «1 класс → 2 класс» каждый сентябрь не
делался вовсе.
"""

from datetime import UTC, datetime

import pytest

from tests.conftest import confirmation_form
NOW = datetime(2026, 9, 7, 10, 0, tzinfo=UTC)


@pytest.fixture
def filled(client, parent_login, conn_factory):
    """Ученик, учитель, предмет, учебник и глава — по одному.

    Заполняется вызовами store, а не отправкой форм: формы добавления проверены
    отдельно, а здесь важно только исходное состояние. На двух десятках тестов
    лишние запросы стоили заметной доли бюджета в 60 секунд.
    """
    from app.profile.store import add_subject, add_teacher
    from app.textbooks.store import add_chapter, add_textbook

    with conn_factory() as conn:
        teacher = add_teacher(conn, "Иванова Мария Петровна")
        subject = add_subject(conn, 1, "Матиматика", year=2026, teacher_id=teacher)
        book = add_textbook(conn, subject, "Математика 5 класс")
        add_chapter(conn, book, "Дроби", number="§ 4")
    parent_login()
    return client


def test_new_subject_reuses_teacher_and_failed_subject_keeps_the_directory(filled, conn_factory):
    base = {"child_id": 1, "year": 2026}
    assert filled.post("/parent/subjects", data={
        **base, "name": "Русский язык", "teacher_name": "Иванова Мария Петровна",
    }, follow_redirects=False).status_code == 303
    assert filled.post("/parent/subjects", data={
        **base, "name": " ", "teacher_name": "Новая запись",
    }).status_code == 400
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM teacher").fetchone()[0] == 1
        assert conn.execute("SELECT teacher_id FROM subject WHERE name = 'Русский язык'").fetchone()[0] == 1


def test_parent_can_switch_back_to_the_only_year_and_set_accessibility(filled, conn_factory):
    with conn_factory() as conn:
        conn.execute("UPDATE child SET active_year = 2027 WHERE id = 1")
        conn.commit()
    page = filled.get("/parent/child/1").text
    assert 'action="/parent/child/1/year"' in page and 'value="2026" selected' in page
    assert filled.post("/parent/child/1/year", data={"year": 2026}, follow_redirects=False).status_code == 303
    assert filled.post("/parent/children/view", data={
        "child_id": 1, "motivation_mode": "game", "tts_enabled": "true",
    }, follow_redirects=False).status_code == 303
    assert "Семейная цель недели" in filled.get("/child/1").text
    with conn_factory() as conn:
        assert conn.execute("SELECT active_year, motivation_mode, tts_enabled FROM child WHERE id = 1").fetchone()[:] == (
            2026, "game", 1,
        )


def test_child_name_and_grade_are_editable(filled, conn_factory):
    """Опечатка в имени и неверный класс — самое частое, и лечилось только SQL."""
    answer = filled.post(
        "/parent/children/edit", data={"child_id": "1", "name": "Михаил", "grade": "6"}
    )

    with conn_factory() as conn:
        child = conn.execute("SELECT name, grade FROM child WHERE id = 1").fetchone()

    assert answer.status_code == 200
    assert dict(child) == {"name": "Михаил", "grade": 6}


def test_editing_keeps_the_same_validation_as_adding(filled):
    """Границы живут в validation и одинаковы для добавления и для правки."""
    blank = filled.post("/parent/children/edit", data={"child_id": "1", "name": " ", "grade": "5"})
    absurd = filled.post(
        "/parent/children/edit", data={"child_id": "1", "name": "Миша", "grade": "99"}
    )

    assert blank.status_code == 400
    assert absurd.status_code == 400


def test_editing_a_vanished_record_answers_404(filled):
    assert (
        filled.post(
            "/parent/children/edit", data={"child_id": "404", "name": "Миша", "grade": "5"}
        ).status_code
        == 404
    )


def test_subject_teacher_and_year_are_editable(filled, conn_factory):
    filled.post("/parent/teachers", data={"full_name": "Петров Пётр Петрович"})

    filled.post(
        "/parent/subjects/edit",
        data={"subject_id": "1", "name": "Математика", "year": "2027", "teacher_id": "2"},
    )

    with conn_factory() as conn:
        subject = conn.execute(
            "SELECT name, year, teacher_id FROM subject WHERE id = 1"
        ).fetchone()

    assert dict(subject) == {"name": "Математика", "year": 2027, "teacher_id": 2}


def test_a_subject_teacher_can_be_cleared_with_the_empty_form_option(filled, conn_factory):
    response = filled.post(
        "/parent/subjects/edit",
        data={"subject_id": "1", "name": "Математика", "year": "2026", "teacher_id": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with conn_factory() as conn:
        assert conn.execute("SELECT teacher_id FROM subject WHERE id = 1").fetchone()[0] is None


def test_an_unknown_account_role_is_rejected_before_inserting(filled, conn_factory):
    response = filled.post(
        "/parent/accounts",
        data={"login": "invalid-role", "password": "пароль-родителя", "role": "admin"},
    )
    assert response.status_code == 400
    with conn_factory() as conn:
        assert conn.execute("SELECT 1 FROM account WHERE login = 'invalid-role'").fetchone() is None


def test_textbook_edition_is_editable(filled, conn_factory):
    """Не та редакция — не те номера задач, и это правится чаще названия."""
    filled.post(
        "/parent/textbooks/edit",
        data={
            "textbook_id": "1",
            "title": "Математика 5 класс",
            "authors": "Виленкин",
            "edition": "3-е издание",
            "year": "2024",
        },
    )

    with conn_factory() as conn:
        book = conn.execute("SELECT edition, year FROM textbook WHERE id = 1").fetchone()

    assert dict(book) == {"edition": "3-е издание", "year": 2024}


def test_chapter_title_and_number_are_editable(filled, conn_factory):
    filled.post(
        "/parent/chapters/edit", data={"chapter_id": "1", "title": "Обыкновенные дроби", "number": "§ 5"}
    )

    with conn_factory() as conn:
        chapter = conn.execute("SELECT title, number FROM chapter WHERE id = 1").fetchone()

    assert dict(chapter) == {"title": "Обыкновенные дроби", "number": "§ 5"}


def test_login_is_editable_without_touching_the_password(filled):
    """Смена логина не должна выбрасывать ребёнка с планшета."""
    filled.post("/parent/accounts/login", data={"account_id": "2", "login": "syn-misha"})

    filled.post("/logout")
    assert filled.post(
        "/login", data={"login": "syn-misha", "password": "пароль-сына"}
    ).status_code == 200


def test_confirmation_lists_what_goes_with_the_record(filled):
    """Каскады в схеме: одна строка DELETE уносит половину контура ребёнка."""
    page = filled.get("/parent/delete/child/1")

    assert page.status_code == 200
    assert "предметов: 1" in page.text
    assert "учебников: 1" in page.text
    assert "глав: 1" in page.text
    assert "входов ребёнка: 1" in page.text


def test_deleting_a_child_takes_the_whole_contour(filled, conn_factory):
    path = "/parent/delete/child/1"
    filled.post(path, data=confirmation_form(filled.get(path)))

    with conn_factory() as conn:
        left = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("child", "subject", "textbook", "chapter", "account")
        }

    assert left == {"child": 0, "subject": 0, "textbook": 0, "chapter": 0, "account": 1}


def test_deleting_a_teacher_leaves_subjects_without_one(filled, conn_factory):
    """`ON DELETE SET NULL`: предмет остаётся, учитель у него исчезает."""
    page = filled.get("/parent/delete/teacher/1")
    filled.post("/parent/delete/teacher/1", data=confirmation_form(page))

    with conn_factory() as conn:
        subject = conn.execute("SELECT teacher_id FROM subject WHERE id = 1").fetchone()

    assert "предметов останутся без учителя: 1" in page.text
    assert subject["teacher_id"] is None


def test_the_last_parent_login_cannot_be_deleted(filled):
    """Первая родительская запись заводится только командой на сервере."""
    warning = filled.get("/parent/delete/account/1")
    refused = filled.post("/parent/delete/account/1", data={"current_password": "секрет-родителя"})

    assert "единственный родительский вход" in warning.text
    assert refused.status_code == 409
    assert filled.get("/parent/children").status_code == 200


def test_a_second_parent_login_can_be_deleted(filled):
    filled.post(
        "/parent/accounts",
        data={"login": "papa", "password": "пароль-папы", "role": "parent",
              "current_password": "секрет-родителя"},
    )

    path = "/parent/delete/account/3"
    assert filled.post(path, data=confirmation_form(filled.get(path))).status_code == 200


def test_stale_delete_confirmation_cannot_remove_a_replacement(filled, conn_factory):
    from app.textbooks.store import add_textbook

    path = "/parent/delete/textbook/1"
    confirmation = confirmation_form(filled.get(path))
    with conn_factory() as conn:
        conn.execute("DELETE FROM textbook WHERE id = 1")
        replacement = add_textbook(conn, 1, "Другое издание")
    assert replacement == 1

    stale = filled.post(path, data=confirmation, follow_redirects=False)
    assert stale.status_code == 409
    assert "Другое издание" in stale.text
    with conn_factory() as conn:
        assert conn.execute("SELECT title FROM textbook WHERE id = 1").fetchone()[0] == "Другое издание"


def test_unknown_kind_or_record_is_not_found(filled):
    assert filled.get("/parent/delete/выдумка/1").status_code == 404
    assert filled.get("/parent/delete/child/404").status_code == 404


def test_parent_can_add_a_second_parent_login(filled):
    """Второй родитель или бабушка заводились только по ssh."""
    created = filled.post(
        "/parent/accounts",
        data={"login": "babushka", "password": "пароль-бабушки", "role": "parent",
              "current_password": "секрет-родителя"},
    )

    filled.post("/logout")
    entered = filled.post("/login", data={"login": "babushka", "password": "пароль-бабушки"})

    assert created.status_code == 200
    assert entered.status_code == 200
    assert filled.get("/parent/children").status_code == 200


def test_a_parent_login_needs_the_longer_password(filled):
    """Под родительским входом виден весь семейный контур — отсюда 8 знаков."""
    short = filled.post(
        "/parent/accounts", data={"login": "babushka", "password": "1234", "role": "parent",
                                  "current_password": "секрет-родителя"}
    )

    assert short.status_code == 400


def test_a_child_login_without_a_child_is_refused(filled):
    """`CHECK ((role = 'child') = (child_id IS NOT NULL))` — это 400, а не 500."""
    orphan = filled.post(
        "/parent/accounts", data={"login": "ничей", "password": "пароль", "role": "child"}
    )

    assert orphan.status_code == 400


def test_current_chapter_is_marked_from_the_child_card(filled, conn_factory):
    """Единственное еженедельное действие родителя — там, куда он и так смотрит."""
    card = filled.get("/child/1")
    marked = filled.post(
        "/parent/chapters/current",
        data={"textbook_id": "1", "chapter_id": "1", "child_id": "1"},
        follow_redirects=False,
    )

    with conn_factory() as conn:
        current = conn.execute("SELECT title FROM chapter WHERE is_current = 1").fetchone()

    assert 'action="/parent/chapters/current"' in card.text, "в карточке нет выбора главы"
    assert marked.status_code == 303
    assert marked.headers["location"] == "/child/1", "родителя увело с карточки в настройки"
    assert current["title"] == "Дроби"


def test_a_child_sees_the_chapter_but_cannot_change_it(filled, client, child_login):
    filled.post("/parent/chapters/current", data={"textbook_id": "1", "chapter_id": "1"})
    filled.post("/logout")
    child_login()

    card = client.get("/child/1")

    assert "Сейчас: Дроби" in card.text
    assert "/parent/chapters/current" not in card.text


def test_current_chapter_mark_can_be_removed(filled, conn_factory):
    """Летом и между темами верного ответа на «что проходим сейчас» нет."""
    filled.post("/parent/chapters/current", data={"textbook_id": "1", "chapter_id": "1"})

    filled.post("/parent/chapters/current/clear", data={"textbook_id": "1"})

    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM chapter WHERE is_current = 1").fetchone()[0] == 0


def test_the_subject_form_offers_the_year_from_the_clock(client, parent_login, monkeypatch):
    """Зашитый в шаблон «2026» неверен с января и двусмыслен в мае."""
    from datetime import UTC, datetime

    import app.web.routes_parent as routes

    parent_login()
    monkeypatch.setattr(routes, "now", lambda: datetime(2027, 3, 1, tzinfo=UTC))

    page = client.get("/parent/child/1")

    assert 'value="2026"' in page.text, "март 2027 — это ещё учебный год 2026/27"

    monkeypatch.setattr(routes, "now", lambda: datetime(2027, 10, 1, tzinfo=UTC))
    assert 'value="2027"' in client.get("/parent/child/1").text


def test_deleting_one_session_keeps_the_files_of_a_shared_task(
    client, conn_factory, accounts, parent_login, settings_env
):
    """`_task_left_alone` оставлял задачу, а `_files_of` стирал её файлы.

    Воспроизведены две сессии одной задачи: удаление первой стирало снимок, а
    вложение со старым путём и второй разбор оставались.
    """
    from datetime import UTC, datetime

    from app.deletion import delete_record
    from app.tutor.store import add_task
    from app.vision.store import add_attachment

    now = datetime(2026, 9, 13, 10, 0, tzinfo=UTC)
    snapshot = settings_env / "files" / "снимок.jpg"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(b"jpeg")

    with conn_factory() as conn:
        task = add_task(conn, 1, "Найди 3/4 от 20", now)
        add_attachment(
            conn, task, kind="image", filename="p.jpg", text="условие",
            path=str(snapshot), moment=now,
        )
        first = conn.execute(
            "INSERT INTO session (child_id, task_id, started_at) VALUES (1, ?, ?) RETURNING id",
            (task, now.isoformat()),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO session (child_id, task_id, started_at) VALUES (1, ?, ?)",
            (task, now.isoformat()),
        )
        conn.commit()

        delete_record(conn, "session", first, NOW)

        assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 1
    assert snapshot.exists(), "файл ещё нужен второму разбору"


def test_a_file_that_would_not_erase_stays_in_the_queue(
    client, conn_factory, accounts, settings_env, monkeypatch
):
    """`OSError` только писался в журнал, а путь терялся навсегда.

    Строк, из которых его можно узнать снова, уже не было: файл оставался на
    шаре, и `purge_media` его не находил.
    """
    from datetime import UTC, datetime
    from pathlib import Path

    from app.deletion import delete_record, erase_pending, pending_erasures
    from app.tutor.store import add_task
    from app.vision.store import add_attachment

    now = datetime(2026, 9, 13, 10, 0, tzinfo=UTC)
    snapshot = settings_env / "files" / "занят.jpg"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(b"jpeg")

    real_unlink = Path.unlink

    def refuses(self, missing_ok=False):
        if self.name == "занят.jpg":
            raise PermissionError("файл занят")
        return real_unlink(self, missing_ok=missing_ok)

    with conn_factory() as conn:
        task = add_task(conn, 1, "Задача", now)
        add_attachment(
            conn, task, kind="image", filename="p.jpg", text="условие",
            path=str(snapshot), moment=now,
        )
        session = conn.execute(
            "INSERT INTO session (child_id, task_id, started_at) VALUES (1, ?, ?) RETURNING id",
            (task, now.isoformat()),
        ).fetchone()[0]
        conn.commit()

        monkeypatch.setattr(Path, "unlink", refuses)
        delete_record(conn, "session", session, NOW)

        assert snapshot.exists()
        assert pending_erasures(conn) == 1, "путь не потерян — он в очереди"

        # Помеха ушла: следующая уборка доделывает работу.
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert erase_pending(conn, NOW) == 1
        assert pending_erasures(conn) == 0
    assert not snapshot.exists()


def test_two_parallel_deletions_leave_a_parent_behind(client, conn_factory, accounts):
    """`with conn` не начинает транзакцию на предшествующих SELECT.

    Оба запроса успевали увидеть второго родителя до первого DELETE, и
    родителей в базе оставалось ноль — а заводится первая запись только
    командой на сервере.
    """
    import threading
    from datetime import UTC, datetime

    from app.accounts import create_account
    from app.deletion import delete_record

    now = datetime(2026, 9, 13, 10, 0, tzinfo=UTC)
    with conn_factory() as conn:
        second = create_account(conn, "papa", "секрет-родителя", role="parent", child_id=None, now=now)

    failures = []
    ready = threading.Barrier(2)

    def remove(account_id):
        with conn_factory() as own:
            ready.wait(timeout=5)
            try:
                delete_record(own, "account", account_id, NOW)
            except Exception as error:  # noqa: BLE001 — нам важен сам факт отказа
                failures.append(error)

    threads = [threading.Thread(target=remove, args=(account,)) for account in (1, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    with conn_factory() as conn:
        left = conn.execute("SELECT COUNT(*) FROM account WHERE role = 'parent'").fetchone()[0]
    assert left >= 1, "семья осталась без входа в настройки"
    assert failures, "одно из двух удалений обязано было отказать"
