"""Поиск файла книги. Разбор выдачи — в быстром наборе, сеть — под маркером.

Кусок разметки взят из живой выдачи каталога 2026-09-07: по запросу
«Виленкин математика 5 класс» он первой строкой отдаёт нужную рабочую тетрадь.
"""

import pytest

from app.books.search import (
    Candidate,
    build_queries,
    direct_files,
    parse_catalogue,
)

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


def test_workbook_is_asked_for_by_its_name():
    """Без слов «рабочая тетрадь» каталог отдаёт учебник — проверено на живом."""
    queries = build_queries("Математика 5 класс", authors="Виленкин", grade=5, kind="workbook")

    assert all(query.startswith("рабочая тетрадь") for query in queries)


def test_query_without_the_author_is_the_second_try():
    """На страницах тетрадей фамилия склоняется: «Виленкина» против «Виленкин»."""
    queries = build_queries("Математика 5 класс", authors="Виленкин", grade=5, kind="workbook")

    assert queries == ["рабочая тетрадь Математика 5 класс Виленкин", "рабочая тетрадь Математика 5 класс"]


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
    """Ссылка приходит формой: на хосте рядом живут forward proxy и локальные модели."""
    from app.books.search import is_public_url

    assert not is_public_url("http://127.0.0.1:11434/api/tags")
    assert not is_public_url("http://localhost/teacher/parent/")
    assert not is_public_url("file:///etc/passwd")
    assert not is_public_url("не ссылка вовсе")


@pytest.mark.integration
def test_public_address_passes_the_check():
    from app.books.search import is_public_url

    assert is_public_url("https://11klasov.net/")
