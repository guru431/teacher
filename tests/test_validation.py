from datetime import UTC, datetime
"""Сервер не верит браузеру: прямой POST — такой же публичный контракт, как форма."""

import pytest

from app.errors import Invalid, NotFound
from app.profile.store import add_child, add_subject
from app.textbooks.store import add_chapter, add_textbook, set_current_chapter

# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)


def test_blank_name_is_refused(client, conn_factory):
    with conn_factory() as conn, pytest.raises(Invalid):
        add_child(conn, "   ", grade=5, login="uch91", password="пароль-ученика", now=NOW)


def test_grade_outside_school_is_refused(client, conn_factory):
    with conn_factory() as conn:
        for grade in (0, 999, -3):
            with pytest.raises(Invalid):
                add_child(conn, "Миша", grade=grade, login="uch910", password="пароль-ученика", now=NOW)


def test_values_are_stripped_before_saving(client, conn_factory):
    with conn_factory() as conn:
        child_id = add_child(conn, "  Миша  ", grade=5, login="uch911", password="пароль-ученика", now=NOW)
        name = conn.execute("SELECT name FROM child WHERE id = ?", (child_id,)).fetchone()

    assert name["name"] == "Миша"


def test_optional_field_of_spaces_becomes_empty(client, conn_factory):
    with conn_factory() as conn:
        child_id = add_child(conn, "Миша", grade=5, login="uch912", password="пароль-ученика", now=NOW)
        subject_id = add_subject(conn, child_id, "Математика", year=2026)
        book = add_textbook(conn, subject_id, "Математика 5", authors="   ")
        authors = conn.execute("SELECT authors FROM textbook WHERE id = ?", (book,)).fetchone()

    assert authors["authors"] is None, "«   » — это не имя автора, а пустое поле"


def test_implausible_year_is_refused(client, conn_factory):
    with conn_factory() as conn:
        child_id = add_child(conn, "Миша", grade=5, login="uch913", password="пароль-ученика", now=NOW)
        with pytest.raises(Invalid):
            add_subject(conn, child_id, "Математика", year=1)


def test_password_of_spaces_is_not_a_password(client):
    from app.web.routes_parent import create_login  # noqa: F401 — контракт формы

    from app.validation import clean_password

    with pytest.raises(Invalid):
        clean_password("    ")


def test_web_form_answers_400_instead_of_500(client, parent_login):
    """Ожидаемая ошибка ввода — это 400 с понятной фразой, а не «что-то сломалось»."""
    parent_login()

    response = client.post(
        "/parent/children",
        data={"name": "  ", "grade": "5", "login": "kto-to", "password": "пароль"},
    )

    assert response.status_code == 400
    assert "Заполните поле" in response.text


def test_duplicate_login_answers_409_without_sql(client, parent_login):
    parent_login()
    client.post(
        "/parent/children",
        data={"name": "Младший", "grade": "1", "login": "doch", "password": "пароль"},
    )

    # Тот же логин второму ученику: занят — это 409, а не текст SQLite наружу.
    repeated = client.post(
        "/parent/children",
        data={"name": "Третий", "grade": "3", "login": "doch", "password": "другой"},
    )

    assert repeated.status_code == 409
    assert "UNIQUE" not in repeated.text and "account" not in repeated.text


def test_missing_reference_answers_400(client, parent_login):
    """Родитель мог открыть страницу до того, как запись удалили в другой вкладке."""
    parent_login()

    response = client.post(
        "/parent/subjects", data={"child_id": "999", "name": "Математика", "year": "2026"}
    )

    assert response.status_code == 400


def test_current_chapter_of_another_textbook_changes_nothing(client, conn_factory):
    """Прямой вызов store тоже не должен стирать верную отметку."""
    with conn_factory() as conn:
        child_id = add_child(conn, "Миша", grade=5, login="uch914", password="пароль-ученика", now=NOW)
        subject_id = add_subject(conn, child_id, "Математика", year=2026)
        first_book = add_textbook(conn, subject_id, "Книга 1")
        second_book = add_textbook(conn, subject_id, "Книга 2")
        own = add_chapter(conn, first_book, "Своя глава")
        alien = add_chapter(conn, second_book, "Чужая глава")
        set_current_chapter(conn, first_book, own)

        with pytest.raises(Invalid):
            set_current_chapter(conn, first_book, alien)

        current = conn.execute(
            "SELECT title FROM chapter WHERE textbook_id = ? AND is_current = 1", (first_book,)
        ).fetchone()

    assert current["title"] == "Своя глава", "верная отметка стёрта ошибочной парой id"


def test_unknown_chapter_is_not_found(client, conn_factory):
    with conn_factory() as conn, pytest.raises(NotFound):
        set_current_chapter(conn, None, 4242)


def test_task_text_keeps_line_breaks(client, conn_factory, accounts):
    """Условие задачи многострочно — и из textarea, и с фотографии.

    `clean_text` отвергал все управляющие символы разом, поэтому распознанная
    задача получала «поле содержит недопустимые символы» и разбор не
    начинался вовсе (поймано на живом 2026-09-07).
    """
    from app.tutor.store import add_task

    with conn_factory() as conn:
        task_id = add_task(conn, 1, "У Маши было 36 конфет.\r\nОна отдала треть.", NOW)
        stored = conn.execute("SELECT text FROM task WHERE id = ?", (task_id,)).fetchone()[0]

    assert stored == "У Маши было 36 конфет.\nОна отдала треть.", "перевод строки сохранён и нормализован"


def test_task_text_keeps_tabs(client, conn_factory, accounts):
    """Текст со страницы PDF приходит с табуляцией — тот же класс отказа.

    Таблица значений из учебника («x\\t1\\t2») получала «поле содержит
    недопустимые символы», и разбор не начинался.
    """
    from app.tutor.store import add_task

    with conn_factory() as conn:
        task_id = add_task(conn, 1, "Заполни таблицу:\nx\t1\t2\ny\t?\t?", NOW)
        stored = conn.execute("SELECT text FROM task WHERE id = ?", (task_id,)).fetchone()[0]

    assert stored == "Заполни таблицу:\nx\t1\t2\ny\t?\t?"


def test_task_text_still_rejects_other_control_characters(client, conn_factory, accounts):
    from app.errors import Invalid
    from app.tutor.store import add_task

    with conn_factory() as conn, pytest.raises(Invalid):
        add_task(conn, 1, "Задача\x00с нулевым байтом", NOW)
