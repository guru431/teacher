import sqlite3

MOTIVATION_MODES = frozenset({"calm", "game"})


def add_child(
    conn: sqlite3.Connection, name: str, grade: int, birth_year: int | None = None
) -> int:
    cursor = conn.execute(
        "INSERT INTO child (name, grade, birth_year) VALUES (?, ?, ?)",
        (name, grade, birth_year),
    )
    conn.commit()
    return int(cursor.lastrowid)


def list_children(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM child ORDER BY id"))


def set_motivation_mode(conn: sqlite3.Connection, child_id: int, mode: str) -> None:
    if mode not in MOTIVATION_MODES:
        raise ValueError(f"неизвестный режим мотивации: {mode}")
    conn.execute("UPDATE child SET motivation_mode = ? WHERE id = ?", (mode, child_id))
    conn.commit()


def add_teacher(
    conn: sqlite3.Connection,
    full_name: str,
    short_name: str | None = None,
    contact: str | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO teacher (full_name, short_name, contact) VALUES (?, ?, ?)",
        (full_name, short_name, contact),
    )
    conn.commit()
    return int(cursor.lastrowid)


def add_subject(
    conn: sqlite3.Connection,
    child_id: int,
    name: str,
    year: int,
    teacher_id: int | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO subject (child_id, name, year, teacher_id) VALUES (?, ?, ?, ?)",
        (child_id, name, year, teacher_id),
    )
    conn.commit()
    return int(cursor.lastrowid)


def list_subjects(conn: sqlite3.Connection, child_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT s.*, t.full_name AS teacher_name"
            " FROM subject s LEFT JOIN teacher t ON t.id = s.teacher_id"
            " WHERE s.child_id = ? ORDER BY s.name",
            (child_id,),
        )
    )
