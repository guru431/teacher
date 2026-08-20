import sqlite3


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
        (subject_id, title, authors, edition, year),
    )
    conn.commit()
    return int(cursor.lastrowid)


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
        (textbook_id, parent_id, number, title, page_from, page_to),
    )
    conn.commit()
    return int(cursor.lastrowid)


def set_current_chapter(
    conn: sqlite3.Connection, textbook_id: int, chapter_id: int
) -> None:
    with conn:
        conn.execute(
            "UPDATE chapter SET is_current = 0 WHERE textbook_id = ?", (textbook_id,)
        )
        conn.execute(
            "UPDATE chapter SET is_current = 1 WHERE id = ? AND textbook_id = ?",
            (chapter_id, textbook_id),
        )


def get_current_chapter(
    conn: sqlite3.Connection, textbook_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM chapter WHERE textbook_id = ? AND is_current = 1", (textbook_id,)
    ).fetchone()
