"""Читалка: приложенный PDF можно открыть, листать и скачать.

Листает встроенный просмотрщик браузера — своей листалки в проекте нет
намеренно (см. спецификацию). Здесь проверяется то, на что просмотрщик
опирается: Range-запросы, тип содержимого и заголовок кэша.
"""

from datetime import UTC, datetime

import pytest

NOW = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)
# Настоящий PDF, а не первые байты: приложенный файл открывается разборщиком
# ДО того, как заменит прежний, и подделка через эту проверку не проходит.
from tests.conftest import PDF_BYTES as PDF


@pytest.fixture
def book_with_file(client, conn_factory, settings_env):
    """Учебник с приложенным файлом у ребёнка #1. client первым — он мигрирует базу."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook, attach_file

    source = settings_env / "source.pdf"
    source.write_bytes(PDF)
    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(conn, subject, "Математика 5 класс")
        attach_file(conn, book, source, settings_env / "files", NOW)
    return book


def test_child_opens_own_book(client, child_login, book_with_file):
    child_login()

    answer = client.get(f"/child/1/book/{book_with_file}/file")

    assert answer.status_code == 200
    assert answer.headers["content-type"] == "application/pdf"
    assert answer.content.startswith(b"%PDF")
    assert answer.headers["content-disposition"].startswith("inline")


def test_download_asks_the_browser_to_save(client, child_login, book_with_file):
    child_login()

    answer = client.get(f"/child/1/book/{book_with_file}/file?download=1")

    assert answer.headers["content-disposition"].startswith("attachment")


def test_page_jump_does_not_refetch_the_whole_book(client, child_login, book_with_file):
    """Range — то, на чём держится листание: просмотрщик тянет одну страницу."""
    child_login()

    answer = client.get(
        f"/child/1/book/{book_with_file}/file", headers={"Range": "bytes=0-3"}
    )

    assert answer.status_code == 206
    assert answer.content == b"%PDF"


def test_book_file_is_cacheable_for_the_viewer(client, child_login, book_with_file):
    """С no-store часть браузеров перекачивает файл на каждый прыжок по оглавлению."""
    child_login()

    answer = client.get(f"/child/1/book/{book_with_file}/file")

    assert answer.headers["cache-control"] == "private, max-age=3600"


def test_pages_still_forbid_caching(client, child_login):
    """Исключение — только файл книги: на страницах имена детей."""
    child_login()

    assert client.get("/child/1").headers["cache-control"] == "private, no-store"


def test_someone_elses_book_is_absent_not_forbidden(
    client, conn_factory, child_login, book_with_file
):
    """404: 403 подтвердил бы, что такая книга существует."""
    from app.profile.store import add_child, add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        other = add_child(
            conn, "Младший", grade=1, login="mladshiy", password="пароль-младшего", now=NOW
        )
        subject = add_subject(conn, other, "Чтение", year=2026)
        foreign = add_textbook(conn, subject, "Букварь")

    child_login()

    assert client.get(f"/child/1/book/{foreign}/file").status_code == 404
    assert client.get(f"/child/2/book/{foreign}/file").status_code == 404


def test_book_without_a_file_says_so(client, parent_login, conn_factory):
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(conn, subject, "Математика 5 класс")

    parent_login()

    assert client.get(f"/child/1/book/{book}/file").status_code == 404


def test_vanished_file_is_404_not_500(client, child_login, book_with_file, conn_factory):
    """Шару пересобрали, файл удалили руками — это 404, а не пятисотка."""
    from pathlib import Path

    with conn_factory() as conn:
        path = conn.execute(
            "SELECT file_path FROM textbook WHERE id = ?", (book_with_file,)
        ).fetchone()["file_path"]
    Path(path).unlink()

    child_login()

    assert client.get(f"/child/1/book/{book_with_file}/file").status_code == 404


def test_book_screen_lists_chapters_with_page_links(
    client, child_login, book_with_file, conn_factory
):
    """Глава открывается на своей странице — якорем, без единой строки своего JS."""
    from app.textbooks.store import add_chapter

    with conn_factory() as conn:
        add_chapter(conn, book_with_file, "Дроби", number="§ 3", page_from=14)

    child_login()
    page = client.get(f"/child/1/book/{book_with_file}")

    assert page.status_code == 200
    assert "Дроби" in page.text
    assert f"/child/1/book/{book_with_file}/file#page=14" in page.text


def test_book_screen_offers_open_and_download(client, child_login, book_with_file):
    child_login()

    page = client.get(f"/child/1/book/{book_with_file}")

    assert f"/child/1/book/{book_with_file}/file" in page.text
    assert f"/child/1/book/{book_with_file}/file?download=1" in page.text


def test_book_screen_of_another_child_is_absent(
    client, child_login, book_with_file, conn_factory
):
    from app.profile.store import add_child, add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        other = add_child(
            conn, "Младший", grade=1, login="mladshiy2", password="пароль-младшего", now=NOW
        )
        foreign = add_textbook(conn, add_subject(conn, other, "Чтение", year=2026), "Букварь")

    child_login()

    assert client.get(f"/child/1/book/{foreign}").status_code == 404


def test_card_links_to_the_book_screen(client, child_login, book_with_file):
    child_login()

    page = client.get("/child/1")

    assert f"/child/1/book/{book_with_file}" in page.text
