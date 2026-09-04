"""Правка и удаление записей. Раздел раньше умел только добавлять.

Опечатка в имени, неверный класс, не тот учитель у предмета, задвоенный учебник
чинились только SQL по ssh — а перевод «1 класс → 2 класс» каждый сентябрь не
делался вовсе.
"""

import pytest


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
    filled.post("/parent/delete/child/1")

    with conn_factory() as conn:
        left = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("child", "subject", "textbook", "chapter", "account")
        }

    assert left == {"child": 0, "subject": 0, "textbook": 0, "chapter": 0, "account": 1}


def test_deleting_a_teacher_leaves_subjects_without_one(filled, conn_factory):
    """`ON DELETE SET NULL`: предмет остаётся, учитель у него исчезает."""
    page = filled.get("/parent/delete/teacher/1")
    filled.post("/parent/delete/teacher/1")

    with conn_factory() as conn:
        subject = conn.execute("SELECT teacher_id FROM subject WHERE id = 1").fetchone()

    assert "предметов останутся без учителя: 1" in page.text
    assert subject["teacher_id"] is None


def test_the_last_parent_login_cannot_be_deleted(filled):
    """Первая родительская запись заводится только командой на сервере."""
    warning = filled.get("/parent/delete/account/1")
    refused = filled.post("/parent/delete/account/1")

    assert "единственный родительский вход" in warning.text
    assert refused.status_code == 409
    assert filled.get("/parent/children").status_code == 200


def test_a_second_parent_login_can_be_deleted(filled):
    filled.post(
        "/parent/accounts",
        data={"login": "papa", "password": "пароль-папы", "role": "parent"},
    )

    assert filled.post("/parent/delete/account/3").status_code == 200


def test_unknown_kind_or_record_is_not_found(filled):
    assert filled.get("/parent/delete/выдумка/1").status_code == 404
    assert filled.get("/parent/delete/child/404").status_code == 404


def test_parent_can_add_a_second_parent_login(filled):
    """Второй родитель или бабушка заводились только по ssh."""
    created = filled.post(
        "/parent/accounts",
        data={"login": "babushka", "password": "пароль-бабушки", "role": "parent"},
    )

    filled.post("/logout")
    entered = filled.post("/login", data={"login": "babushka", "password": "пароль-бабушки"})

    assert created.status_code == 200
    assert entered.status_code == 200
    assert filled.get("/parent/children").status_code == 200


def test_a_parent_login_needs_the_longer_password(filled):
    """Под родительским входом виден весь семейный контур — отсюда 8 знаков."""
    short = filled.post(
        "/parent/accounts", data={"login": "babushka", "password": "1234", "role": "parent"}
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

    page = client.get("/parent/children")

    assert 'value="2026"' in page.text, "март 2027 — это ещё учебный год 2026/27"

    monkeypatch.setattr(routes, "now", lambda: datetime(2027, 10, 1, tzinfo=UTC))
    assert 'value="2027"' in client.get("/parent/children").text
