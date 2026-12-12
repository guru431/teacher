"""Начало учебного года: перевод в следующий класс и перенос предметов.

Операция необратима и повторяема — два нажатия подряд отправили бы
пятиклассника в седьмой класс, поэтому факт начала года записывается в базе.
"""

import re
from datetime import UTC, datetime

import pytest

from app.errors import Conflict
from app.profile.store import (
    add_child,
    add_subject,
    add_teacher,
    list_subjects,
    school_year_of,
    school_year_plan,
    start_school_year,
)
from app.textbooks.store import add_chapter, add_textbook

MOMENT = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
# Учётные записи учеников заводятся вместе с ними — нужна отметка времени.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("moment", "year"),
    [
        (datetime(2026, 9, 1, tzinfo=UTC), 2026),
        (datetime(2026, 8, 31, 21, 30, tzinfo=UTC), 2026),
        (datetime(2026, 12, 31, tzinfo=UTC), 2026),
        (datetime(2027, 1, 1, tzinfo=UTC), 2026),
        (datetime(2027, 8, 31, tzinfo=UTC), 2026),
        (datetime(2027, 9, 1, tzinfo=UTC), 2027),
    ],
)
def test_school_year_is_counted_from_september(moment, year, monkeypatch):
    """Учебный год называется по сентябрю, а не по календарю."""
    monkeypatch.setenv("TEACHER_TZ", "Europe/Moscow")
    assert school_year_of(moment) == year


def test_every_child_moves_up_a_grade(client, conn_factory):
    with conn_factory() as conn:
        add_child(conn, "Младший", grade=1, login="uch61", password="пароль-ученика", now=NOW)
        add_child(conn, "Старший", grade=5, login="uch62", password="пароль-ученика", now=NOW)

        start_school_year(conn, 2026, MOMENT, copy_subjects=False)
        grades = [row["grade"] for row in conn.execute("SELECT grade FROM child ORDER BY id")]

    assert grades == [2, 6]


def test_the_last_grade_does_not_grow(client, conn_factory):
    """Одиннадцатый класс последний, и `grade` ограничен схемой."""
    with conn_factory() as conn:
        add_child(conn, "Выпускник", grade=11, login="uch71", password="пароль-ученика", now=NOW)

        start_school_year(conn, 2026, MOMENT, copy_subjects=False)

        assert conn.execute("SELECT grade FROM child").fetchone()["grade"] == 11


def test_subjects_move_with_their_teachers_but_books_stay(client, conn_factory):
    """Предметы и учителя переезжают, книги — нет.

    Книги прошлого класса шестикласснику не нужны, а копировались они списком
    колонок, из которого выпали и `kind`, и `isbn`, и файл: рабочая тетрадь
    становилась учебником, ISBN пропадал, а приложенный PDF с часами
    распознавания оставался у старой записи.
    """
    with conn_factory() as conn:
        child = add_child(conn, "Миша", grade=5, login="uch76", password="пароль-ученика", now=NOW)
        teacher = add_teacher(conn, "Анна Петровна")
        subject = add_subject(conn, child, "Математика", year=2025, teacher_id=teacher)
        book = add_textbook(
            conn, subject, "Математика 5 класс", edition="2-е издание", kind="workbook"
        )
        add_chapter(conn, book, "Дроби")

        moved = start_school_year(conn, 2026, MOMENT, copy_subjects=True)

        fresh = conn.execute(
            "SELECT id, name, teacher_id FROM subject WHERE year = 2026"
        ).fetchone()
        books = conn.execute(
            "SELECT COUNT(*) FROM textbook WHERE subject_id = ?", (fresh["id"],)
        ).fetchone()[0]
        # Старая запись на месте — вместе с видом, файлом и главами.
        kept = conn.execute("SELECT kind FROM textbook WHERE id = ?", (book,)).fetchone()

    assert moved == {"children": 1, "subjects": 1}
    assert fresh["name"] == "Математика"
    assert fresh["teacher_id"] == teacher, "учитель переезжает вместе с предметом"
    assert books == 0, "книги нового года родитель заводит сам"
    assert kept["kind"] == "workbook", "прошлогодняя тетрадь осталась тетрадью"


def test_a_subject_set_up_ahead_is_not_copied_twice(client, conn_factory):
    """Предмет нового года можно завести заранее, и перенос заводил его второй раз.

    Уникальности у `subject` нет, так что в новом году появлялись две
    «Математики», а копия сетки (`copy_period`) сопоставляет предметы по
    названию и взяла бы одну из двух наугад.
    """
    with conn_factory() as conn:
        child = add_child(conn, "Миша", grade=5, login="uch83", password="пароль-ученика", now=NOW)
        add_subject(conn, child, "Математика", year=2025)
        add_subject(conn, child, "Русский язык", year=2025)
        add_subject(conn, child, "Математика", year=2026)

        plan = school_year_plan(conn, 2026)
        moved = start_school_year(conn, 2026, MOMENT, copy_subjects=True)
        names = [
            row["name"]
            for row in conn.execute("SELECT name FROM subject WHERE year = 2026 ORDER BY name")
        ]

    assert plan["subjects"] == 1, "план называет то, что действительно перенесётся"
    assert moved["subjects"] == 1
    assert names == ["Математика", "Русский язык"]


def test_subjects_stay_put_when_the_parent_says_so(client, conn_factory):
    with conn_factory() as conn:
        child = add_child(conn, "Миша", grade=5, login="uch77", password="пароль-ученика", now=NOW)
        add_subject(conn, child, "Математика", year=2025)

        start_school_year(conn, 2026, MOMENT, copy_subjects=False)

        assert conn.execute("SELECT COUNT(*) FROM subject WHERE year = 2026").fetchone()[0] == 0


def test_the_year_moves_even_when_subjects_are_not_copied(client, conn_factory):
    """Переход без переноса предметов оставлял действующим прошлый год.

    Предметы нового года, заведённые после перехода руками, в рабочие списки
    не попадали: там по-прежнему стояла прошлогодняя программа.
    """
    with conn_factory() as conn:
        child = add_child(conn, "Миша", grade=5, login="uch82", password="пароль-ученика", now=NOW)
        add_subject(conn, child, "Математика", year=2025)

        start_school_year(conn, 2026, MOMENT, copy_subjects=False)
        while_empty = [row["name"] for row in list_subjects(conn, child)]
        add_subject(conn, child, "Алгебра", year=2026)
        filled = [row["name"] for row in list_subjects(conn, child)]

    assert while_empty == ["Математика"], "пока новый год пуст, списки держатся на прошлом"
    assert filled == ["Алгебра"]


def test_the_same_year_cannot_be_started_twice(client, conn_factory):
    """Иначе двойное нажатие переводит пятиклассника в седьмой класс."""
    with conn_factory() as conn:
        add_child(conn, "Миша", grade=5, login="uch78", password="пароль-ученика", now=NOW)
        start_school_year(conn, 2026, MOMENT, copy_subjects=False)

        with pytest.raises(Conflict):
            start_school_year(conn, 2026, MOMENT, copy_subjects=False)

        assert conn.execute("SELECT grade FROM child").fetchone()["grade"] == 6


def test_the_plan_changes_nothing_by_itself(client, conn_factory):
    """Родитель должен видеть список до нажатия — операция необратима."""
    with conn_factory() as conn:
        add_child(conn, "Миша", grade=5, login="uch79", password="пароль-ученика", now=NOW)
        add_subject(conn, add_child(conn, "Маша", grade=1, login="uch81", password="пароль-ученика", now=NOW), "Чтение", year=2025)

        plan = school_year_plan(conn, 2026)

        assert plan["children"][0] == {"name": "Миша", "grade": 5, "next_grade": 6}
        assert plan["subjects"] == 1
        assert plan["started"] is False
        assert conn.execute("SELECT grade FROM child WHERE id = 1").fetchone()["grade"] == 5


def _plan_form(screen):
    return {
        name: re.search(rf'name="{name}" value="([^"]+)"', screen.text)[1]
        for name in ("year", "stamp")
    }


def test_the_screen_shows_the_plan_and_starts_the_year(client, parent_login, conn_factory, monkeypatch):
    monkeypatch.setattr("app.web.routes_parent.now", lambda: MOMENT)
    parent_login()

    screen = client.get("/parent/school-year")
    started = client.post("/parent/school-year", data={**_plan_form(screen), "copy_subjects": "true"})
    again = client.get("/parent/school-year")

    with conn_factory() as conn:
        grade = conn.execute("SELECT grade FROM child WHERE id = 1").fetchone()["grade"]

    assert "Старший: 5 класс" in screen.text
    assert started.status_code == 200
    assert grade == 6
    assert "уже начат" in again.text


def test_a_changed_school_year_plan_needs_new_confirmation(client, parent_login, conn_factory, monkeypatch):
    monkeypatch.setattr("app.web.routes_parent.now", lambda: MOMENT)
    parent_login()
    initial = _plan_form(client.get("/parent/school-year"))

    with conn_factory() as conn:
        add_child(conn, "Новый ученик", grade=3, login="uch91", password="пароль-ученика", now=NOW)

    refreshed = client.post("/parent/school-year", data=initial)
    assert refreshed.status_code == 409
    assert "Новый ученик: 3 класс" in refreshed.text
    with conn_factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM school_year").fetchone()[0] == 0
        assert [row["grade"] for row in conn.execute("SELECT grade FROM child ORDER BY id")] == [5, 3]

    assert client.post("/parent/school-year", data=_plan_form(refreshed), follow_redirects=False).status_code == 303


def test_the_school_year_screen_is_parent_only(client, child_login):
    child_login()

    assert client.get("/parent/school-year").status_code == 403
