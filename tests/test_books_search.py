"""Поиск файла книги. Разбор выдачи — в быстром наборе, сеть — под маркером.

Кусок разметки взят из живой выдачи каталога 2026-09-07: по запросу
«Виленкин математика 5 класс» он первой строкой отдаёт нужную рабочую тетрадь.
"""

from pathlib import Path

import pytest

from app.books.search import (
    Candidate,
    build_queries,
    direct_files,
    parse_catalogue,
)
from app.errors import Invalid
from tests.conftest import PDF_BYTES


def _download_test_pdf(url, target, *, page_url=None, deadline=None):
    return target.write_bytes(PDF_BYTES)

SEARCH_PAGE = """
<div class="searchitem">
<a href="https://11klasov.net/48-rabochaya-tetrad-po-matematike-5-klass-vilenkina.html">
Рабочая тетрадь по математике. 5 класс - Виленкина Н.Я. &quot;Математика: 5 класс&quot;</a>
</div>
<div class="searchitem">
<a href="https://11klasov.net/49-matematika-5-klass-uchebnik-vilenkin.html">Математика. 5 класс - Виленкин Н.Я.</a>
</div>
<a href="https://11klasov.net/index.php?do=lostpassword">Восстановить пароль</a>
<a href="/5-klass/">5 класс</a>
"""

BOOK_PAGE = """
<a href="https://so.11klasov.net/uploads/files/matematika-5-tetrad.pdf">Скачать</a>
<img src="/uploads/mini/full/84/9fdf46.jpg">
"""

CATALOGUE_PAGE = """
<div class="dl-item dl-file dl-file--pdf">
  <a class="dl-view" href="#" data-id="25311" onclick="return openReader(this)">Читать</a>
  <a href="https://so.11klasov.net/index.php?do=download&amp;id=25311" class="dl-btn" download>Скачать</a>
</div>
<br>Часть 2
<div class="dl-item dl-file dl-file--pdf">
  <a href="https://so.11klasov.net/index.php?do=download&amp;id=25312" class="dl-btn" download>Скачать</a>
</div>
<a href="https://so.11klasov.net/index.php?do=lostpassword">Восстановить пароль</a>
"""


def test_workbook_is_asked_for_by_its_name():
    """Без слов «рабочая тетрадь» каталог отдаёт учебник — проверено на живом."""
    queries = build_queries("Математика 5 класс", authors="Виленкин", grade=5, kind="workbook")

    assert all(query.startswith("рабочая тетрадь") for query in queries)


def test_yo_is_folded_in_the_query():
    """«Ткачёва» — ноль результатов, «Ткачева» — нужная тетрадь (живой замер)."""
    queries = build_queries("Математика 5 класс", authors="Ткачёва", grade=5, kind="workbook")

    assert all("ё" not in query for query in queries)


def test_the_author_is_not_asked_for_at_all():
    """В каталоге фамилия в родительном падеже — в запросе она обнуляет выдачу."""
    queries = build_queries("Математика 5 класс", authors="Виленкин", grade=5, kind="workbook")

    assert queries == ["рабочая тетрадь Математика 5 класс"]


def test_candidates_with_the_author_come_first():
    """«Виленкин» входит в «Виленкина» — этого и довольно, чтобы поднять нужное."""
    from app.books.search import rank_by_author

    ranked = rank_by_author(
        [
            Candidate(title="Математика. 5 класс - Мерзляк А.Г.", url="https://11klasov.net/1.html"),
            Candidate(title="Рабочая тетрадь - Виленкина Н.Я.", url="https://11klasov.net/2.html"),
        ],
        "Виленкин Н.Я.",
    )

    assert ranked[0].url == "https://11klasov.net/2.html"


def test_a_womans_surname_is_matched_by_its_stem():
    """«Ладыженская» в «Ладыженской» не входит — а основа «Ладыженск» входит."""
    from app.books.search import rank_by_author

    ranked = rank_by_author(
        [
            Candidate(title="Рабочая тетрадь - Заяцева О.Н.", url="https://11klasov.net/1.html"),
            Candidate(
                title="Рабочая тетрадь. К учебнику Ладыженской Т.А.",
                url="https://11klasov.net/2.html",
            ),
        ],
        "Ладыженская Т. А.",
    )

    assert ranked[0].url == "https://11klasov.net/2.html"


def test_ranking_keeps_the_catalogue_order_inside_a_group():
    from app.books.search import rank_by_author

    same = [
        Candidate(title="Первый", url="https://11klasov.net/1.html"),
        Candidate(title="Второй", url="https://11klasov.net/2.html"),
    ]

    assert rank_by_author(same, "Виленкин") == same


def test_isbn_is_the_first_step_of_the_ladder():
    """Единственный точный идентификатор издания — с него и начинаем."""
    queries = build_queries(
        "Математика 5 класс", authors="Виленкин", grade=5, isbn="978-5-09-102530-9"
    )

    assert queries[0] == "978-5-09-102530-9"
    assert len(queries) == 2


def test_textbook_query_does_not_ask_for_a_workbook():
    queries = build_queries("Математика 5 класс", authors="Виленкин", grade=5, kind="textbook")

    assert all("тетрадь" not in query for query in queries)


def test_grade_is_not_repeated_when_the_title_already_has_it():
    """Каталог ищет по всем словам: «5 класс» дважды сужает выдачу до нуля."""
    queries = build_queries("Математика 5 класс", grade=5, kind="textbook")

    assert queries == ["Математика 5 класс"]


def test_workbook_named_a_workbook_is_not_asked_twice():
    queries = build_queries("Тетрадь по математике 5 класс", kind="workbook")

    assert queries == ["Тетрадь по математике 5 класс"]


def test_search_results_keep_titles_and_skip_service_links():
    found = parse_catalogue(SEARCH_PAGE)

    assert found[0] == Candidate(
        title='Рабочая тетрадь по математике. 5 класс - Виленкина Н.Я. "Математика: 5 класс"',
        url="https://11klasov.net/48-rabochaya-tetrad-po-matematike-5-klass-vilenkina.html",
    )
    assert len(found) == 2
    assert all("lostpassword" not in item.url for item in found)


def test_repeated_link_is_listed_once():
    found = parse_catalogue(SEARCH_PAGE + SEARCH_PAGE)

    assert len(found) == 2


def test_direct_file_is_found_on_the_book_page():
    assert direct_files(BOOK_PAGE) == [
        "https://so.11klasov.net/uploads/files/matematika-5-tetrad.pdf"
    ]


def test_page_without_a_file_offers_nothing():
    """Так устроен so.11klasov.net: файл за регистрацией, прямой ссылки нет."""
    assert direct_files(BOOK_PAGE.replace(".pdf", ".html")) == []


def test_download_buttons_are_found_in_order():
    """Каталог отдаёт файл кнопкой, а не ссылкой на .pdf — проверено на живом."""
    assert direct_files(CATALOGUE_PAGE) == [
        "https://so.11klasov.net/index.php?do=download&id=25311",
        "https://so.11klasov.net/index.php?do=download&id=25312",
    ]


def test_service_links_are_not_files():
    assert direct_files('<a href="https://11klasov.net/index.php?do=register">Регистрация</a>') == []


@pytest.mark.integration
def test_catalogue_answers_and_finds_the_workbook():
    from app.books.search import find

    found = find("Математика 5 класс", "Виленкин", 5, "workbook")

    assert found, "каталог ничего не нашёл — проверьте доступность 11klasov.net"
    assert any("тетрад" in item.title.lower() for item in found)


@pytest.mark.integration
def test_catalogue_finds_a_textbook_by_author():
    from app.books.search import find

    found = find("Математика 5 класс", "Виленкин", 5, "textbook")

    assert any("виленкин" in item.title.lower() for item in found)


def test_html_pretending_to_be_a_book_is_rejected():
    """Страница-заглушка с верным заголовком положила бы в библиотеку HTML."""
    from app.books.search import check_pdf
    from app.errors import Invalid

    with pytest.raises(Invalid):
        check_pdf(b"<!doctype html><html>", "application/pdf")


def test_wrong_content_type_is_rejected():
    from app.books.search import check_pdf
    from app.errors import Invalid

    with pytest.raises(Invalid):
        check_pdf(b"%PDF-1.7", "text/html; charset=utf-8")


def test_real_pdf_passes():
    from app.books.search import check_pdf

    check_pdf(b"%PDF-1.7\n%\xe2\xe3", "application/pdf")


def test_service_does_not_fetch_its_own_network():
    """Ссылки на локальные сервисы отвергаются."""
    from app.books.search import is_public_url

    assert not is_public_url("http://127.0.0.1:11434/api/tags")
    assert not is_public_url("http://localhost/teacher/parent/")
    assert not is_public_url("file:///etc/passwd")
    assert not is_public_url("не ссылка вовсе")


@pytest.mark.integration
def test_public_address_passes_the_check():
    from app.books.search import is_public_url

    assert is_public_url("https://11klasov.net/")


def test_file_is_attached_only_when_the_edition_is_confirmed(
    client, parent_login, conn_factory, monkeypatch
):
    """Сам сервис прикладывает книгу только при совпавшем ISBN.

    Совпадения названия мало: у одного учебника бывает несколько вёрсток с
    разной нумерацией задач, и «упражнение 12» в чужой вёрстке — другая задача.
    """
    from app.books.search import Look
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(conn, subject, "Математика 5", isbn="978-5-09-102538-5")

    monkeypatch.setattr(
        "app.web.routes_parent.find",
        lambda title, authors, grade, kind, isbn: [
            Candidate(title="Математика. 5 класс", url="https://example.org/1.html")
        ],
    )
    attached = {}
    monkeypatch.setattr(
        "app.web.routes_parent.attach_from_url",
        lambda conn, book_id, url, root, moment, page_url=None: attached.update(
            {"url": url, "book": book_id}
        ),
    )
    parent_login()

    # ISBN не совпал: файл есть, но прикладывать его сервис не вправе.
    monkeypatch.setattr(
        "app.web.routes_parent.look_at",
        lambda url, isbn: Look(file_urls=("https://example.org/1.pdf",), isbn_matches=False),
    )
    page = client.post(f"/parent/books/{book}/find", data={"child_id": "1"})

    assert page.status_code == 200
    assert not attached, "издание не подтверждено — выбирает родитель"
    assert "https://example.org/1.pdf" in page.text, "кнопка «это она» всё равно есть"

    # ISBN совпал — это та самая книга.
    monkeypatch.setattr(
        "app.web.routes_parent.look_at",
        lambda url, isbn: Look(file_urls=("https://example.org/1.pdf",), isbn_matches=True),
    )
    answer = client.post(
        f"/parent/books/{book}/find", data={"child_id": "1"}, follow_redirects=False
    )

    assert answer.status_code == 303
    assert attached == {"url": "https://example.org/1.pdf", "book": book}

    def failed_attach(*args, **kwargs):
        raise Invalid("Файл по этой ссылке не скачался.")

    monkeypatch.setattr("app.web.routes_parent.attach_from_url", failed_attach)
    page = client.post(f"/parent/books/{book}/find", data={"child_id": "1"})
    assert page.status_code == 200
    assert "ISBN совпал, но файл не удалось приложить автоматически" in page.text
    assert "https://example.org/1.pdf" in page.text


def test_isbn_on_the_page_is_matched_whatever_the_hyphens(client):
    """ISBN на странице каталога расставлен дефисами как попало."""
    from app.books.search import _mentions_isbn

    page = "<p>ISBN: 978-5-09-102538-5</p>"
    assert _mentions_isbn(page, "9785091025385") is True
    assert _mentions_isbn(page, "978-5-09-102538-5") is True
    assert _mentions_isbn(page, "978-5-09-999999-9") is False
    assert _mentions_isbn(page, None) is False


def test_candidate_without_direct_files_keeps_its_page_link(
    client, parent_login, conn_factory, monkeypatch
):
    """Страница без прямого файла остаётся доступной родителю."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", year=2026), "Математика 5")

    monkeypatch.setattr(
        "app.web.routes_parent.find",
        lambda title, authors, grade, kind, isbn: [
            Candidate(title="Математика. 5 класс", url="https://example.org/1.html")
        ],
    )
    from app.books.search import Look

    monkeypatch.setattr(
        "app.web.routes_parent.look_at",
        lambda url, isbn: Look(file_urls=(), isbn_matches=False),
    )

    parent_login()
    page = client.post(f"/parent/books/{book}/find", data={"child_id": "1"})

    assert page.status_code == 200
    assert "https://example.org/1.html" in page.text
    assert "Математика. 5 класс" in page.text
    assert "не найдено ссылки на файл" in page.text


def test_a_candidate_page_that_did_not_open_keeps_the_others(
    client, parent_login, conn_factory, monkeypatch
):
    """Страница одного кандидата не открылась — выдача терялась целиком.

    Поиск уже ответил, родитель прождал его, и сбой на первой странице
    превращал всё в «каталог не отвечает», хотя вторая лежала с файлом.
    """
    from app.books.search import Look
    from app.errors import Invalid
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", year=2026), "Математика 5")

    found = [
        Candidate(title="Математика. 5 класс. Часть 1", url="https://example.org/1.html"),
        Candidate(title="Математика. 5 класс. Часть 2", url="https://example.org/2.html"),
    ]
    monkeypatch.setattr("app.web.routes_parent.find", lambda *args: found)
    monkeypatch.setattr("app.web.routes_parent.find_companion", lambda *args: found)

    def look(url, isbn):
        if url.endswith("/1.html"):
            raise Invalid("Каталог учебников сейчас не отвечает.")
        return Look(file_urls=("https://example.org/2.pdf",), isbn_matches=False)

    monkeypatch.setattr("app.web.routes_parent.look_at", look)
    parent_login()

    for screen in (f"/parent/books/{book}/find", f"/parent/books/{book}/companion"):
        page = client.post(screen, data={"child_id": "1"})

        assert page.status_code == 200, screen
        assert "Часть 1" in page.text and "https://example.org/1.html" in page.text
        assert "страница не открылась" in page.text
        assert "https://example.org/2.pdf" in page.text, "второй кандидат с файлом на месте"


def test_a_page_with_two_parts_offers_both(client, parent_login, conn_factory, monkeypatch):
    """Часть 2 пропадала молча: `look_at` возвращал только первую ссылку."""
    from app.books.search import Look
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", year=2026), "Математика 5")

    monkeypatch.setattr(
        "app.web.routes_parent.find",
        lambda title, authors, grade, kind, isbn: [
            Candidate(title="Математика. 5 класс", url="https://example.org/1.html")
        ],
    )
    monkeypatch.setattr(
        "app.web.routes_parent.look_at",
        lambda url, isbn: Look(
            file_urls=("https://example.org/part1.pdf", "https://example.org/part2.pdf"),
            isbn_matches=False,
        ),
    )
    parent_login()

    page = client.post(f"/parent/books/{book}/find", data={"child_id": "1"})

    assert "part1.pdf" in page.text
    assert "part2.pdf" in page.text
    assert "Часть 1" in page.text and "Часть 2" in page.text


def test_search_finding_nothing_says_so(client, parent_login, conn_factory, monkeypatch):
    from app.features import states
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", year=2026), "Математика 5")

    monkeypatch.setattr("app.web.routes_parent.find", lambda title, authors, grade, kind, isbn: [])

    parent_login()
    page = client.post(f"/parent/books/{book}/find", data={"child_id": "1"})

    assert page.status_code == 200
    assert "не нашёл" in page.text.lower()

    def failed(*args):
        raise Invalid("Каталог не отвечает.")

    def catalogue_state():
        with conn_factory() as conn:
            return next(row["state"] for row in states(conn) if row["key"] == "catalogue")

    assert catalogue_state() == "ok"
    monkeypatch.setattr("app.web.routes_parent.find", failed)
    assert client.post(f"/parent/books/{book}/find").status_code == 400
    assert catalogue_state() == "failed"


def test_a_workbook_query_is_built_from_the_subject():
    """«Математика. 5 класс. Часть 1» каталог не находит, «математик» — находит.

    Замер на живом 2026-09-15: все десять учебников семьи, отданные запросом
    целиком, дали ноль; предмет с обрезанным окончанием — от одной до девяти
    тетрадей. Окончание режется потому, что в заголовке предмет стоит в
    косвенном падеже: «рабочая тетрадь ПО МАТЕМАТИКЕ».
    """
    from app.books.search import companion_queries

    assert companion_queries("Математика", 5) == [
        "рабочая тетрадь Математик 5 класс",
        "Математик 5 класс рабочая тетрадь",
    ]
    assert companion_queries("Русский язык", 5)[0] == "рабочая тетрадь Русск язык 5 класс"
    assert companion_queries("Биология", None) == [
        "рабочая тетрадь Биологи",
        "Биологи рабочая тетрадь",
    ]


def test_both_orders_are_asked_and_their_answers_joined(monkeypatch):
    """Порядок слов в запросе решает: заголовки тетрадей двух разных укладов.

    «Рабочая тетрадь по математике. 5 класс» видна одной формулировке,
    «Математика. 5 класс. Базовый уровень. Рабочая тетрадь» — другой, и
    остановка на первой непустой выдаче прятала вторую целиком (замер на
    живом 2026-09-15: так терялась тетрадь к нынешнему учебнику).
    """
    from app.books import search as module

    answers = {
        "рабочая тетрадь Математик 5 класс": [
            Candidate(title="Рабочая тетрадь по математике. 5 класс", url="https://11klasov.net/48.html")
        ],
        "Математик 5 класс рабочая тетрадь": [
            Candidate(title="Рабочая тетрадь по математике. 5 класс", url="https://11klasov.net/48.html"),
            Candidate(title="Математика. 5 класс. Рабочая тетрадь - Ткачева", url="https://11klasov.net/20483.html"),
        ],
    }
    monkeypatch.setattr(module, "search", lambda query: answers[query])

    found = module.find_companion("Математика", None, 5)

    assert [item.url for item in found] == [
        "https://11klasov.net/48.html",
        "https://11klasov.net/20483.html",
    ], "выдачи складываются, повтор считается один раз"


def test_a_textbook_query_keeps_the_title_as_it_is():
    """Стемминг — только для тетради: файл учебника ищется по его названию."""
    assert build_queries("Математика 5 класс", grade=5) == ["Математика 5 класс"]


def test_a_workbook_is_looked_for_by_the_subject(client, parent_login, conn_factory, monkeypatch):
    """Запрос собирается из предмета и класса ребёнка, а не из названия книги."""
    from app.books.search import Look
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(
            conn, subject, "Математика. 5 класс. Часть 1", authors="Виленкин Н.Я."
        )

    asked = {}

    def fake_find(subject_name, authors, grade, kind):
        asked.update(
            {"subject": subject_name, "authors": authors, "grade": grade, "kind": kind}
        )
        return [Candidate(title="Рабочая тетрадь - Виленкина", url="https://example.org/48.html")]

    monkeypatch.setattr("app.web.routes_parent.find_companion", fake_find)
    monkeypatch.setattr(
        "app.web.routes_parent.look_at",
        lambda url, isbn: Look(file_urls=("https://example.org/t.pdf",), isbn_matches=False),
    )
    parent_login()

    page = client.post(f"/parent/books/{book}/companion", data={"child_id": "1"})

    assert page.status_code == 200
    assert asked == {
        "subject": "Математика",
        "authors": "Виленкин Н.Я.",
        "grade": 5,
        "kind": "workbook",
    }, "название учебника и его ISBN к тетради не относятся"
    assert f"/parent/subjects/{subject}/companion" in page.text


def test_a_workbook_is_created_from_the_catalogue(client, parent_login, conn_factory, monkeypatch):
    from app.books.search import Look
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)

    monkeypatch.setattr(
        "app.web.routes_parent.look_at",
        lambda url, isbn: Look(file_urls=("https://example.org/t.pdf",), isbn_matches=False),
    )
    attached = []

    def fake_fetch(url, target, *, page_url=None, deadline=None):
        attached.append((url, page_url))
        return _download_test_pdf(url, target)

    monkeypatch.setattr("app.books.search.fetch_pdf_to", fake_fetch)
    parent_login()

    answer = client.post(
        f"/parent/subjects/{subject}/companion",
        data={
            "page_url": "https://example.org/20483.html",
            "title": "Математика. 5 класс. Рабочая тетрадь - Ткачева М.В.",
            "url": "https://example.org/t.pdf",
            "child_id": "1",
        },
        follow_redirects=False,
    )

    assert answer.status_code == 303
    with conn_factory() as conn:
        books = list(conn.execute("SELECT * FROM textbook WHERE subject_id = ?", (subject,)))
    assert len(books) == 1
    assert books[0]["kind"] == "workbook"
    assert books[0]["title"] == "Математика. 5 класс. Рабочая тетрадь - Ткачева М.В."
    assert Path(books[0]["file_path"]).read_bytes() == PDF_BYTES
    assert attached == [
        ("https://example.org/t.pdf", "https://example.org/20483.html")
    ]


def test_two_parts_become_two_records(client, parent_login, conn_factory, monkeypatch):
    """Одна запись — один файл: части учебников уже заведены так же."""
    from app.books.search import Look
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)

    monkeypatch.setattr(
        "app.web.routes_parent.look_at",
        lambda url, isbn: Look(
            file_urls=("https://example.org/p1.pdf", "https://example.org/p2.pdf"),
            isbn_matches=False,
        ),
    )
    monkeypatch.setattr("app.books.search.fetch_pdf_to", _download_test_pdf)
    parent_login()

    client.post(
        f"/parent/subjects/{subject}/companion",
        data={"page_url": "https://example.org/20483.html", "title": "Тетрадь", "child_id": "1"},
        follow_redirects=False,
    )

    with conn_factory() as conn:
        titles = [
            row["title"]
            for row in conn.execute(
                "SELECT title FROM textbook WHERE subject_id = ? ORDER BY title", (subject,)
            )
        ]
    assert titles == ["Тетрадь. Часть 1", "Тетрадь. Часть 2"]


def test_failed_second_part_leaves_no_companion_and_can_be_retried(
    client, parent_login, conn_factory, monkeypatch, settings_env,
):
    from app.books.search import Look
    from app.config import get_settings
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
    files = ("https://example.org/p1.pdf", "https://example.org/p2.pdf")
    monkeypatch.setattr("app.web.routes_parent.look_at", lambda *args: Look(files, False))

    def download_with_failure(url, target, *, page_url=None, deadline=None):
        with conn_factory() as conn:
            assert conn.execute("SELECT COUNT(*) FROM textbook").fetchone()[0] == 0
        if url == files[1]:
            raise Invalid("Вторая часть не скачалась.")
        return _download_test_pdf(url, target)

    monkeypatch.setattr("app.books.search.fetch_pdf_to", download_with_failure)
    parent_login()
    route = f"/parent/subjects/{subject}/companion"
    form = {"page_url": "https://example.org/book.html", "title": "Тетрадь"}
    assert client.post(route, data=form).status_code == 400
    assert not list((get_settings().files_root / "textbooks").glob("*.pdf"))
    monkeypatch.setattr("app.books.search.fetch_pdf_to", _download_test_pdf)
    assert client.post(route, data=form, follow_redirects=False).status_code == 303
    with conn_factory() as conn:
        books = conn.execute("SELECT file_path, parse_status FROM textbook ORDER BY id").fetchall()
    assert [row["parse_status"] for row in books] == ["failed", "failed"]
    assert all(Path(row["file_path"]).is_file() for row in books)


def test_a_page_without_files_says_so(client, parent_login, conn_factory, monkeypatch):
    from app.books.search import Look
    from app.profile.store import add_subject

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)

    monkeypatch.setattr(
        "app.web.routes_parent.look_at", lambda url, isbn: Look(file_urls=(), isbn_matches=False)
    )
    parent_login()

    answer = client.post(
        f"/parent/subjects/{subject}/companion",
        data={"page_url": "https://example.org/20483.html", "title": "Тетрадь", "child_id": "1"},
    )

    assert answer.status_code == 400
    with conn_factory() as conn:
        assert not list(conn.execute("SELECT id FROM textbook WHERE subject_id = ?", (subject,)))


def test_child_cannot_look_for_workbooks(client, child_login, conn_factory):
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", year=2026), "Математика 5")

    child_login()

    assert client.post(f"/parent/books/{book}/companion", data={"child_id": "1"}).status_code == 403


def test_child_cannot_search_for_files(client, child_login, conn_factory):
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        book = add_textbook(conn, add_subject(conn, 1, "Математика", year=2026), "Математика 5")

    child_login()

    assert client.post(f"/parent/books/{book}/find", data={"child_id": "1"}).status_code == 403


def test_a_redirect_to_a_home_address_is_refused(monkeypatch, tmp_path):
    """Перенаправление на локальный адрес отвергается."""
    from app.books import search

    monkeypatch.setattr(search, "is_public_url", lambda url: "example.org" in url)
    handler = search.PublicOnlyRedirects()

    with pytest.raises(Invalid, match="внутренний адрес"):
        handler.redirect_request(
            None, None, 302, "Found", {}, "http://127.0.0.1:18080/book.pdf"
        )


def test_a_catalogue_serving_octet_stream_is_not_refused():
    """Каталоги отдают книгу как `octet-stream` — решает подпись, а не заголовок."""
    from app.books.search import check_pdf

    check_pdf(b"%PDF-1.7", "application/octet-stream")
    with pytest.raises(Invalid):
        check_pdf(b"<!doctype html>", "application/octet-stream")


@pytest.mark.parametrize("address", ["100.64.0.1", "224.0.0.1", "ff02::1", "::ffff:100.64.0.1"])
def test_non_public_resolutions_are_refused(address, monkeypatch):
    from app.books import search

    monkeypatch.setattr(search.socket, "getaddrinfo", lambda *a, **k: [(None,) * 4 + ((address, 0),)])
    assert not search.is_public_url("https://example.org/book.pdf")
    assert not search.is_public_url("http://[::1")


def test_catalogue_reads_only_http_and_https_and_limits_html(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    from app.books import search

    opener = search._opener()
    assert set(opener.handle_open) == {"http", "https"}
    monkeypatch.setattr(search, "MAX_HTML_BYTES", 10)
    sample = BytesIO(b"123456789012345")

    class OpenPage(BytesIO):
        def read(self, size=-1):
            assert size == 11
            return super().read(size)

    monkeypatch.setattr(search, "_opener", lambda: SimpleNamespace(
        open=lambda *a, **k: OpenPage(sample.getvalue()),
    ))
    with pytest.raises(Invalid, match="слишком большая"):
        search._fetch_text("https://example.org/book.html")


def test_catalogue_redirect_closes_body_without_reading(monkeypatch):
    from email.message import Message
    from types import SimpleNamespace

    from app.books import search

    monkeypatch.setattr(search, "is_public_url", lambda url: True)
    closed = []

    def denied():
        pytest.fail("redirect body must not be read")

    handler = search.PublicOnlyRedirects()
    handler.parent = SimpleNamespace(open=lambda request, timeout: request.full_url)
    request = search.urllib.request.Request("https://example.org/book.html")
    request.timeout = 1
    headers = Message()
    headers["Location"] = "/book.pdf"
    response = handler.http_error_308(
        request, SimpleNamespace(close=lambda: closed.append(True), read=denied),
        308, "Redirect", headers,
    )
    assert response == "https://example.org/book.pdf"
    assert closed


def test_the_book_page_is_opened_before_the_file(monkeypatch, tmp_path):
    """Каталог отдаёт файл только сессии, открывавшей страницу книги.

    Без cookie возвращается html: проверено на живом 2026-09-15 — тот же
    адрес `do=download` отвечал страницей, а с `PHPSESSID` и `Referer` отдал
    PDF на 8.4 МБ.
    """
    from app.books import search

    opened = []

    class FakeAnswer:
        def __init__(self, body):
            self.headers = {"Content-Type": "application/pdf"}
            self.body = body

        def read(self, size=None):
            head, self.body = self.body[:size], self.body[size:]
            return head

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeOpener:
        addheaders = []

        def open(self, request, timeout=None):
            opened.append((request.full_url, dict(request.header_items())))
            return FakeAnswer(b"%PDF-1.4" + b"0" * search.MIN_PDF_BYTES)

    monkeypatch.setattr(search, "is_public_url", lambda url: True)
    monkeypatch.setattr(search, "_opener", FakeOpener)

    size = search.fetch_pdf_to(
        "https://example.org/index.php?do=download&id=1",
        tmp_path / "book.pdf",
        page_url="https://example.org/20483-kniga.html",
    )

    assert size > search.MIN_PDF_BYTES
    assert opened[0][0] == "https://example.org/20483-kniga.html", "сперва страница — за cookie"
    assert opened[1][0] == "https://example.org/index.php?do=download&id=1"
    assert opened[1][1].get("Referer") == "https://example.org/20483-kniga.html"


def test_the_page_is_opened_on_the_host_that_serves_the_file():
    """Страницы книг на 11klasov.net, файлы на зеркале so.11klasov.net.

    Кнопка скачивания отдаёт PDF только с `Referer` на её собственный хост:
    замер 2026-09-15 — с `Referer` на 11klasov.net возвращался html, с
    `Referer` на so.11klasov.net тот же адрес отдал PDF на 10.6 МБ.
    """
    from app.books.search import _page_beside

    assert _page_beside(
        "https://so.11klasov.net/index.php?do=download&id=16473",
        "https://11klasov.net/13546-rabochaja-tetrad.html",
    ) == "https://so.11klasov.net/13546-rabochaja-tetrad.html"

    # Чужой сайт не переписывается: подмена хоста — приём для одного каталога,
    # а не общее правило.
    assert _page_beside(
        "https://files.example.net/book.pdf", "https://example.org/kniga.html"
    ) == "https://example.org/kniga.html"

    # Тот же хост — адрес не трогаем вовсе.
    assert _page_beside(
        "https://example.org/book.pdf", "https://example.org/kniga.html"
    ) == "https://example.org/kniga.html"


def test_a_page_address_inside_the_house_is_refused(monkeypatch, tmp_path):
    """`page_url` приходит формой наравне с адресом файла — проверяется так же."""
    from app.books import search

    monkeypatch.setattr(search, "is_public_url", lambda url: "example.org" in url)

    with pytest.raises(Invalid):
        search.fetch_pdf_to(
            "https://example.org/book.pdf",
            tmp_path / "book.pdf",
            page_url="http://127.0.0.1:18080/book.html",
        )


@pytest.mark.parametrize("download", [False, True])
def test_an_interrupted_catalogue_response_is_reported_as_invalid(
    monkeypatch, tmp_path, download,
):
    from contextlib import nullcontext
    from http.client import IncompleteRead
    from types import SimpleNamespace

    from app.books import search

    def read(size=None):
        if size == 8:
            return b"%PDF-1.7"
        raise IncompleteRead(b"partial body")

    response = SimpleNamespace(read=read, headers={"Content-Type": "application/pdf"})
    opener = SimpleNamespace(open=lambda *args, **kwargs: nullcontext(response))
    monkeypatch.setattr(search, "_opener", lambda: opener)
    monkeypatch.setattr(search, "is_public_url", lambda url: True)

    with pytest.raises(Invalid, match="не скачался" if download else "не отвечает"):
        if download:
            search.fetch_pdf_to("https://example.org/book.pdf", tmp_path / "book.pdf")
        else:
            search.search("Математика")


def test_a_truncated_pdf_with_content_length_is_rejected(monkeypatch, tmp_path):
    from http.client import HTTPResponse
    from io import BytesIO
    from types import SimpleNamespace

    from app.books import search

    payload = b"%PDF-1.7" + b"0" * search.MIN_PDF_BYTES
    headers = (
        "HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n"
        f"Content-Length: {len(payload) + 10}\r\n\r\n"
    )
    socket = SimpleNamespace(makefile=lambda *args: BytesIO(headers.encode() + payload))
    response = HTTPResponse(socket)
    response.begin()
    monkeypatch.setattr(search, "_opener", lambda: SimpleNamespace(open=lambda *a, **k: response))
    monkeypatch.setattr(search, "is_public_url", lambda url: True)

    with pytest.raises(Invalid, match="скачался не полностью"):
        search.fetch_pdf_to("https://example.org/book.pdf", tmp_path / "book.pdf")


def test_a_file_is_streamed_to_disk_and_cut_at_the_limit(monkeypatch, tmp_path):
    """200 МБ в память на хосте со свободным гигабайтом — не вариант."""
    from app.books import search

    monkeypatch.setattr(search, "MAX_PDF_BYTES", (1 << 20) + 17)

    class FakeAnswer:
        def __init__(self):
            self.headers = {"Content-Type": "application/pdf"}
            self.left = search.MAX_PDF_BYTES + (1 << 20)

        def read(self, size=None):
            if size == 8:
                return b"%PDF-1.7"
            sent = min(size or self.left, self.left)
            self.left -= sent
            return b"0" * sent

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(search, "is_public_url", lambda url: True)
    monkeypatch.setattr(
        search, "_opener",
        lambda: type("O", (), {"open": lambda self, r, timeout=None: FakeAnswer()})(),
    )

    target = tmp_path / "book.pdf"
    with pytest.raises(Invalid, match="больше 200 МБ"):
        search.fetch_pdf_to("https://example.org/book.pdf", target)
    assert target.stat().st_size <= search.MAX_PDF_BYTES


def test_tests_are_asked_for_by_their_own_word():
    """Сборник тестов подбирается так же, как тетрадь, — другим словом."""
    from app.books.search import companion_queries

    assert companion_queries("Математика", 5, "tests") == [
        "тесты Математик 5 класс",
        "Математик 5 класс тесты",
    ]


def test_a_test_book_is_looked_for_and_created(client, parent_login, conn_factory, monkeypatch):
    """Вид книги идёт от кнопки до записи: подбор — экран — заведение."""
    from app.books.search import Look
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(conn, subject, "Математика. 5 класс", authors="Виленкин Н.Я.")

    asked = {}

    def fake_find(subject_name, authors, grade, kind):
        asked["kind"] = kind
        return [
            Candidate(
                title="Тесты по математике. 5 класс - Рудницкая В.Н.",
                url="https://example.org/2710.html",
            )
        ]

    monkeypatch.setattr("app.web.routes_parent.find_companion", fake_find)
    monkeypatch.setattr(
        "app.web.routes_parent.look_at",
        lambda url, isbn: Look(file_urls=("https://example.org/t.pdf",), isbn_matches=False),
    )
    monkeypatch.setattr("app.books.search.fetch_pdf_to", _download_test_pdf)
    parent_login()

    page = client.post(f"/parent/books/{book}/companion", data={"child_id": "1", "kind": "tests"})

    assert asked["kind"] == "tests"
    assert "тесты" in page.text.lower()

    answer = client.post(
        f"/parent/subjects/{subject}/companion",
        data={
            "page_url": "https://example.org/2710.html",
            "title": "Тесты по математике. 5 класс - Рудницкая В.Н.",
            "url": "https://example.org/t.pdf",
            "kind": "tests",
            "child_id": "1",
        },
        follow_redirects=False,
    )

    assert answer.status_code == 303
    with conn_factory() as conn:
        row = conn.execute(
            "SELECT kind, title FROM textbook WHERE subject_id = ? ORDER BY id DESC LIMIT 1",
            (subject,),
        ).fetchone()
    assert row["kind"] == "tests"


def test_an_unknown_companion_kind_is_refused(client, parent_login, conn_factory):
    """Вид приходит формой — значит, прислать могут что угодно."""
    from app.profile.store import add_subject
    from app.textbooks.store import add_textbook

    with conn_factory() as conn:
        subject = add_subject(conn, 1, "Математика", year=2026)
        book = add_textbook(conn, subject, "Математика. 5 класс")

    parent_login()

    assert client.post(
        f"/parent/books/{book}/companion", data={"child_id": "1", "kind": "atlas"}
    ).status_code == 400
    assert client.post(
        f"/parent/subjects/{subject}/companion",
        data={"page_url": "https://example.org/1.html", "title": "Атлас", "kind": "atlas"},
    ).status_code == 400


# --- находка авто-ревью 2026-09-19: адрес между проверкой и соединением -----


def test_a_name_that_changes_its_address_after_the_check_is_refused(monkeypatch, tmp_path):
    """Имя проверено, а соединение шло по адресу, разрешённому ЗАНОВО.

    Адрес файла при этом даже не надо подставлять руками: ссылки на файлы
    сервис берёт из html страницы каталога, а хост в них не ограничен ничем.
    """
    import socket

    from app.books import search

    # Проверка имени пройдена — так это и выглядит снаружи: у DNS есть и
    # публичный ответ, он и попал в `is_public_url`.
    monkeypatch.setattr(search, "is_public_url", lambda url: True)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 80))
        ],
    )

    with pytest.raises(Invalid, match="внутри дома"):
        search.fetch_pdf_to("http://podmena.example.org/book.pdf", tmp_path / "book.pdf")

    assert not (tmp_path / "book.pdf").exists()


def test_a_public_address_is_still_connected_to(monkeypatch):
    """Обратная сторона той же проверки: наружный адрес проходит.

    Иначе «закрыто» означало бы «не работает»: каталог тоже живёт в интернете.
    """
    import socket

    from app.books import search

    created = []
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 80))
        ],
    )
    monkeypatch.setattr(
        socket, "create_connection", lambda address, *args, **kwargs: created.append(address)
    )

    search._connect_public(("11klasov.net", 443), 15)

    assert created == [("93.184.216.34", 443)], "соединяемся ровно проверенным адресом"
