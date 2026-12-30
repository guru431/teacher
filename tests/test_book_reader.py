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


def test_a_fresh_upload_is_parsed_from_the_local_copy(
    client, parent_login, conn_factory, settings_env, monkeypatch
):
    """Разбор сразу после загрузки читал PDF заново с шары, без дедлайна.

    Файл в этот момент ещё лежит на локальном диске, а недоступная CIFS висит
    бесконечно — и это запросный путь родителя.
    """
    from pathlib import Path

    from app.profile.store import add_subject
    from app.textbooks import pdf as pdf_module
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(conn, subject, "Математика 5 класс")
    read_from = []

    def pages(path):
        read_from.append(Path(path))
        return ["Глава 1. Дроби\n" + "текст главы " * 40]

    monkeypatch.setattr(pdf_module, "read_pages", pages)
    parent_login()

    answer = client.post(
        f"/parent/textbooks/{book}/file",
        files={"file": ("book.pdf", PDF, "application/pdf")},
        follow_redirects=False,
    )

    assert answer.status_code == 303
    share = settings_env / "files"
    assert read_from
    assert all(share not in path.parents for path in read_from), read_from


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


def test_book_screen_lists_chapters_through_the_chapter_screen(
    client, child_login, book_with_file, conn_factory
):
    """Оглавление ведёт на экран главы, а не прямо в PDF.

    Место чтения запоминает именно экран главы, и при ссылке в файл
    «Продолжить чтение» не появлялось никогда: обычный путь через полку его не
    задевал. У книги без файла название вообще не было ссылкой — распознанный
    текст главы прочитать было негде. Со страницы главы PDF открывается одной
    кнопкой, и вот там якорь уже физический.
    """
    from app.textbooks.store import add_chapter

    with conn_factory() as conn:
        chapter_id = add_chapter(
            conn, book_with_file, "Дроби", number="§ 3", page_from=14
        )

    child_login()
    page = client.get(f"/child/1/book/{book_with_file}")

    assert page.status_code == 200
    assert "Дроби" in page.text
    assert f"/child/1/chapter/{chapter_id}" in page.text
    assert 'data-pdf-page="14" hidden' in page.text
    # Прямой ссылки в файл из оглавления больше нет: она обходила запоминание.
    assert f"/file#page=14" not in page.text


def test_parent_can_maintain_chapters_and_compare_pdf_numbering(
    client, parent_login, book_with_file, conn_factory,
):
    from app.textbooks.store import add_chapter, list_chapters, set_page_offset

    book = book_with_file
    with conn_factory() as conn:
        first = add_chapter(conn, book, "Дроби", page_from=14)
        next_chapter = add_chapter(conn, book, "Второй фрагмент", page_from=15)
        set_page_offset(conn, book, 2)

    parent_login()
    url = f"/parent/textbooks/{book}/chapters"
    settings = client.get("/parent/child/1").text
    assert f"/child/1/book/{book}/file#page=14" in settings
    assert "печатная с. 12 → лист 14" in settings
    assert f'href="{url}"' in settings
    page = client.get(url)
    assert page.status_code == 200 and "Объединить с предыдущей" in page.text
    response = client.post(
        "/parent/chapters/edit",
        data={"chapter_id": first, "title": "Обыкновенные дроби", "return_to_chapters": "true"},
        follow_redirects=False,
    )
    assert response.headers["location"] == f"{url}#chapter-{first}"
    assert client.post(
        f"{url}/{next_chapter}/merge", data={"previous_id": first}, follow_redirects=False,
    ).status_code == 303
    with conn_factory() as conn:
        [chapter] = list_chapters(conn, book)
        assert chapter["title"] == "Обыкновенные дроби"
        assert (chapter["page_from"], chapter["page_to"]) == (14, 15)


def test_reading_through_the_table_of_contents_is_remembered(
    client, child_login, book_with_file, conn_factory
):
    """Полка → книга → глава → назад: «Продолжить чтение» знает, где остановились."""
    from app.textbooks.store import add_chapter

    with conn_factory() as conn:
        chapter_id = add_chapter(
            conn, book_with_file, "Дроби", number="§ 3", page_from=14
        )

    child_login()
    client.get(f"/child/1/chapter/{chapter_id}")
    page = client.get(f"/child/1/book/{book_with_file}")

    assert "Продолжить чтение: Дроби" in page.text


def test_a_parent_looking_at_a_chapter_does_not_move_the_childs_place(
    client, parent_login, book_with_file, conn_factory
):
    """Место чтения — ребёнка. Родитель видит его экраны, но читает не он.

    Родитель, заглянувший в книгу проверить оглавление, переписывал ребёнку
    «Продолжить чтение» на свою главу.
    """
    from app.textbooks.store import add_chapter

    with conn_factory() as conn:
        chapter_id = add_chapter(conn, book_with_file, "Дроби", number="§ 3")

    parent_login()
    assert client.get(f"/child/1/chapter/{chapter_id}").status_code == 200

    with conn_factory() as conn:
        place = conn.execute(
            "SELECT last_chapter_id FROM textbook WHERE id = ?", (book_with_file,)
        ).fetchone()["last_chapter_id"]
    assert place is None


def test_a_failed_upload_leaves_no_staged_file(
    client, parent_login, conn_factory, settings_env, monkeypatch
):
    """Сбой записи (диск полон, обрыв клиента) оставлял PDF рядом с базой.

    Уборка стояла в `finally`, до которого исключение из цикла записи не
    доходило. На хосте свободно около гигабайта — повторные сбои копили бы мусор
    на том же диске, что и база.
    """
    import tempfile

    from app.config import get_settings
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", year=2026), "Математика 5")

    real = tempfile.NamedTemporaryFile

    def full_disk(*args, **kwargs):
        handle = real(*args, **kwargs)

        def write(chunk):
            raise OSError(28, "No space left on device")

        handle.write = write
        return handle

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", full_disk)
    parent_login()

    with pytest.raises(OSError):
        client.post(
            f"/parent/textbooks/{book}/file",
            files={"file": ("book.pdf", PDF, "application/pdf")},
        )

    assert list(get_settings().db_path.parent.glob("*.pdf")) == []


def test_book_screen_offers_open_and_download(client, child_login, book_with_file):
    child_login()

    page = client.get(f"/child/1/book/{book_with_file}")

    assert f"/child/1/book/{book_with_file}/file" in page.text
    assert f"/child/1/book/{book_with_file}/file?download=1" in page.text


def test_only_the_book_file_may_be_framed_by_our_own_pages(client, child_login, book_with_file):
    """На компьютере книга открывается во встроенном окне рядом с оглавлением.

    `'self'` — только у файла книги: остальные страницы не вставляет в кадр
    другие страницы сервиса.
    """
    child_login()

    book = client.get(f"/child/1/book/{book_with_file}/file").headers["content-security-policy"]
    screen = client.get(f"/child/1/book/{book_with_file}").headers["content-security-policy"]

    assert "frame-ancestors 'self'" in book
    assert "frame-ancestors 'none'" not in book
    assert "frame-ancestors 'none'" in screen


def test_book_screen_leaves_the_frame_to_the_script(client, child_login, book_with_file):
    """Разметка даёт адрес, кадр заводит `app.js` — и только там, где PDF в кадре
    показывается. Кадр в самой разметке грузил бы книгу и на планшете, который
    её там не покажет; вкладка «Открыть книгу» остаётся у всех."""
    child_login()

    page = client.get(f"/child/1/book/{book_with_file}").text

    assert f'data-book-frame="/child/1/book/{book_with_file}/file"' in page
    assert "<iframe" not in page
    assert 'target="_blank"' in page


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


def test_shelf_filters_accept_the_all_option(client, child_login, book_with_file):
    """Вариант «Все» форма отправляет пустым значением — это не 422.

    FastAPI прощает ОТСУТСТВИЕ параметра, но не пустую строку на месте числа:
    обычное нажатие «Показать» без выбранного предмета отвечало 422, и вместе
    с ним ломались поиск по названию и фильтр по виду.
    """
    child_login()

    page = client.get("/child/1/books?subject=&kind=&q=")

    assert page.status_code == 200
    assert "Математика 5 класс" in page.text

    found = client.get("/child/1/books?subject=&kind=&q=Математика")
    assert found.status_code == 200
    assert "Математика 5 класс" in found.text
    # На телефоне строка книги перестраивается в два уровня — по этому классу.
    # Несжимаемые предмет и состояние оставляли названию около 50 px из 290:
    # «Биология» превращалась в «Биоло…», а часть издания пропадала совсем.
    assert 'class="book-row"' in page.text


def test_shelf_search_ignores_case_and_wildcards(client, child_login, book_with_file):
    """Поиск по названию шёл через `LIKE`.

    SQLite не знает регистра кириллицы — «математика» не находила «Математика
    5 класс», — а `%` из строки поиска работал подстановкой и находил всё.
    """
    child_login()

    found = client.get("/child/1/books", params={"q": "математика"})
    assert "Математика 5 класс" in found.text

    wildcard = client.get("/child/1/books", params={"q": "%"})
    assert "Математика 5 класс" not in wildcard.text


def test_shelf_shows_only_the_current_school_year(
    client, child_login, conn_factory, settings_env
):
    """Полка и её фильтр показывают один и тот же набор — текущий год.

    Условие сравнивало год предмета с ним же (всегда истинно) и пропускало
    книги всех лет: прошлогодняя стояла среди нынешних, а выбрать её предмет
    в фильтре было нельзя — списка за тот год в фильтре нет.
    """
    from app.profile.store import add_subject, set_active_year
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        old = add_subject(conn, 1, "Математика", year=2025)
        new = add_subject(conn, 1, "Математика", year=2026)
        add_textbook(conn, old, "Математика 4 класс")
        add_textbook(conn, new, "Математика 5 класс")
        set_active_year(conn, 1, 2026)

    child_login()
    page = client.get("/child/1/books")

    assert "Математика 5 класс" in page.text
    assert "Математика 4 класс" not in page.text
