import sqlite3

from app.errors import Invalid, NotFound
from app.validation import (
    AUTHORS_MAX,
    CHAPTER_NUMBER_MAX,
    EDITION_MAX,
    TITLE_MAX,
    clean_optional_text,
    clean_publish_year,
    clean_text,
)


def add_textbook(
    conn: sqlite3.Connection,
    subject_id: int,
    title: str,
    authors: str | None = None,
    edition: str | None = None,
    year: int | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO textbook (subject_id, title, authors, edition, year)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            subject_id,
            clean_text(title, field="Название", max_length=TITLE_MAX),
            clean_optional_text(authors, field="Авторы", max_length=AUTHORS_MAX),
            clean_optional_text(edition, field="Редакция", max_length=EDITION_MAX),
            clean_publish_year(year),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def update_textbook(
    conn: sqlite3.Connection,
    textbook_id: int,
    title: str,
    authors: str | None,
    edition: str | None,
    year: int | None,
) -> None:
    """Редакция правится наравне с названием: не та редакция — не те номера задач."""
    updated = conn.execute(
        "UPDATE textbook SET title = ?, authors = ?, edition = ?, year = ? WHERE id = ?",
        (
            clean_text(title, field="Название", max_length=TITLE_MAX),
            clean_optional_text(authors, field="Авторы", max_length=AUTHORS_MAX),
            clean_optional_text(edition, field="Редакция", max_length=EDITION_MAX),
            clean_publish_year(year),
            textbook_id,
        ),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такого учебника нет.")


def list_textbooks(conn: sqlite3.Connection, subject_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM textbook WHERE subject_id = ? ORDER BY title", (subject_id,)
        )
    )


def add_chapter(
    conn: sqlite3.Connection,
    textbook_id: int,
    title: str,
    number: str | None = None,
    parent_id: int | None = None,
    page_from: int | None = None,
    page_to: int | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO chapter (textbook_id, parent_id, number, title, page_from, page_to)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            textbook_id,
            parent_id,
            clean_optional_text(number, field="Номер", max_length=CHAPTER_NUMBER_MAX),
            clean_text(title, field="Название главы", max_length=TITLE_MAX),
            page_from,
            page_to,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def list_chapters(conn: sqlite3.Connection, textbook_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM chapter WHERE textbook_id = ? ORDER BY id", (textbook_id,)
        )
    )


def update_chapter(
    conn: sqlite3.Connection, chapter_id: int, title: str, number: str | None
) -> None:
    updated = conn.execute(
        "UPDATE chapter SET title = ?, number = ? WHERE id = ?",
        (
            clean_text(title, field="Название главы", max_length=TITLE_MAX),
            clean_optional_text(number, field="Номер", max_length=CHAPTER_NUMBER_MAX),
            chapter_id,
        ),
    )
    conn.commit()
    if updated.rowcount != 1:
        raise NotFound("Такой главы нет.")


def set_current_chapter(
    conn: sqlite3.Connection, textbook_id: int | None, chapter_id: int
) -> int:
    """Отметить главу текущей. Возвращает учебник, в котором она отмечена.

    Принадлежность проверяется ДО изменения. Прежний порядок был обратным:
    сначала снимался флаг со всего учебника, потом шёл `UPDATE ... WHERE id = ?
    AND textbook_id = ?` без проверки `rowcount`. Для главы из другой книги
    транзакция успешно фиксировала состояние «текущей главы нет вовсе» —
    верная отметка молча стиралась ошибочной парой идентификаторов.

    `textbook_id = None` означает «взять учебник из самой главы»: интерфейс
    выбирает главу списком, и пара идентификаторов там не может разойтись.
    """
    chapter = conn.execute(
        "SELECT textbook_id FROM chapter WHERE id = ?", (chapter_id,)
    ).fetchone()
    if chapter is None:
        raise NotFound("Такой главы нет.")
    if textbook_id is not None and textbook_id != chapter["textbook_id"]:
        raise Invalid("Эта глава относится к другому учебнику.")

    owner = int(chapter["textbook_id"])
    with conn:
        conn.execute("UPDATE chapter SET is_current = 0 WHERE textbook_id = ?", (owner,))
        marked = conn.execute(
            "UPDATE chapter SET is_current = 1 WHERE id = ?", (chapter_id,)
        )
        if marked.rowcount != 1:  # pragma: no cover — глава проверена выше
            raise NotFound("Такой главы нет.")
    return owner


def clear_current_chapter(conn: sqlite3.Connection, textbook_id: int) -> None:
    """Снять отметку текущей главы в учебнике.

    Летом и между темами верного ответа на «что проходим сейчас» нет, а отметка
    висела до тех пор, пока её не перебьют другой главой: снять её было нечем.
    """
    conn.execute("UPDATE chapter SET is_current = 0 WHERE textbook_id = ?", (textbook_id,))
    conn.commit()


def get_current_chapter(
    conn: sqlite3.Connection, textbook_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM chapter WHERE textbook_id = ? AND is_current = 1", (textbook_id,)
    ).fetchone()
