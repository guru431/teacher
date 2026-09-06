"""Разбор задачи — то, ради чего сервис затевался.

Ребёнок приносит задачу, помощник ведёт его лестницей подсказок и ни на одной
ступени не называет ответ. Экран без единой строки JavaScript: каждая кнопка —
обычная форма, ответ — 303 на тот же разбор. Поток ответа по мере генерации
(SSE) сюда не завозится намеренно: подсказка короткая, а ради неё пришлось бы
заводить скрипты на странице, которых нет во всём проекте.
"""

import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.clock import now
from app.config import get_settings
from app.profile.store import list_subjects, view_classes
from app.tutor import dialog
from app.tutor.homework import (
    add_homework,
    answer_quiz_item,
    link_homework_to_task,
    list_homework,
    make_quiz,
    quiz_items,
    quiz_score,
    set_homework_status,
)
from app.tutor.motivation import standing
from app.vision.store import (
    drop_original,
    read_task_from_photo,
    retention_of,
    store_upload,
    transcribe,
)
from app.tutor.store import (
    add_task,
    answer_practice,
    check_answer,
    finish,
    hint,
    history,
    make_practice,
    mark_confused,
    recent_sessions,
    session_of,
    start_session,
)
from app.web.auth import current_account
from app.web.deps import get_conn, template_globals

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()


def _child_or_404(conn: sqlite3.Connection, account: dict, child_id: int) -> sqlite3.Row:
    if account["role"] == "child" and account["child_id"] != child_id:
        raise HTTPException(status_code=404, detail="Такой карточки нет.")
    child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
    if child is None:
        raise HTTPException(status_code=404, detail="Такой карточки нет.")
    return child


def _back_to_session(session_id: int) -> RedirectResponse:
    return RedirectResponse(
        f"{get_settings().base_path}/session/{session_id}", status_code=303
    )


@router.get("/child/{child_id}/ask")
def ask_screen(
    request: Request,
    child_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    child = _child_or_404(conn, account, child_id)
    return templates.TemplateResponse(
        request,
        "tutor_ask.html",
        {
            "child": child,
            "subjects": list_subjects(conn, child_id),
            "sessions": recent_sessions(conn, child_id, limit=8),
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "ask",
            **template_globals(),
        },
    )


@router.post("/child/{child_id}/ask")
def create_task(
    child_id: int,
    text: str = Form(...),
    subject_id: int | None = Form(None),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Задача ребёнка. Ответ сюда не вводится: его знает не ребёнок, а учебник."""
    _child_or_404(conn, account, child_id)
    moment = now()
    # Текущая глава отмеченного учебника — контекст для правила: ребёнок
    # работает в той главе, которую проходят сейчас.
    chapter = conn.execute(
        "SELECT ch.id FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
        " WHERE ch.is_current = 1 AND b.subject_id = ? LIMIT 1",
        (subject_id,),
    ).fetchone() if subject_id else None

    task_id = add_task(
        conn,
        child_id,
        text,
        moment,
        subject_id=subject_id,
        chapter_id=chapter["id"] if chapter else None,
    )
    session_id = start_session(conn, child_id, task_id, moment)
    hint(conn, session_id, child_id, moment)
    return _back_to_session(session_id)


@router.post("/child/{child_id}/ask/photo")
async def create_task_from_photo(
    child_id: int,
    file: UploadFile = File(...),
    subject_id: int | None = Form(None),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Задача с фотографии. Снимок распознаётся дома и по умолчанию удаляется.

    Распознанный текст попадает в задачу и виден и ребёнку, и родителю — это
    и есть предпросмотр из docs/data-lifecycle.md: разбор идёт по тексту, а не
    по картинке, и ошибку распознавания видно сразу.
    """
    _child_or_404(conn, account, child_id)
    settings = get_settings()
    saved = store_upload(await file.read(), file.filename or "", settings.files_root, kind="image")

    try:
        text = read_task_from_photo(conn, saved)
    except Exception:
        drop_original(saved)
        raise

    keep = retention_of(conn).keep_originals
    if not keep:
        drop_original(saved)

    moment = now()
    task_id = add_task(
        conn,
        child_id,
        text,
        moment,
        subject_id=subject_id,
        source="photo",
        image_path=str(saved) if keep else None,
    )
    if keep:
        conn.execute("UPDATE task SET original_kept = 1 WHERE id = ?", (task_id,))
        conn.commit()

    session_id = start_session(conn, child_id, task_id, moment)
    hint(conn, session_id, child_id, moment)
    return _back_to_session(session_id)


@router.post("/child/{child_id}/ask/voice")
async def create_task_from_voice(
    child_id: int,
    file: UploadFile = File(...),
    subject_id: int | None = Form(None),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Задача голосом. Запись уходит в Whisper на storage-host и удаляется всегда.

    Для записи не нужен ни один скрипт: `<input type="file" capture>` на
    телефоне открывает диктофон сам.
    """
    _child_or_404(conn, account, child_id)
    settings = get_settings()
    saved = store_upload(await file.read(), file.filename or "", settings.files_root, kind="audio")

    try:
        text = transcribe(saved)
    finally:
        # Запись не хранится ни при каких настройках: в документе обещан только
        # распознанный текст.
        drop_original(saved)

    moment = now()
    task_id = add_task(conn, child_id, text, moment, subject_id=subject_id, source="voice")
    session_id = start_session(conn, child_id, task_id, moment)
    hint(conn, session_id, child_id, moment)
    return _back_to_session(session_id)


@router.get("/session/{session_id}")
def session_screen(
    request: Request,
    session_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    child_id = account["child_id"] if account["role"] == "child" else None
    row = conn.execute("SELECT child_id FROM session WHERE id = ?", (session_id,)).fetchone()
    if row is None or (child_id is not None and row["child_id"] != child_id):
        raise HTTPException(status_code=404, detail="Такого разбора нет.")

    session = session_of(conn, session_id, row["child_id"])
    child = conn.execute("SELECT * FROM child WHERE id = ?", (row["child_id"],)).fetchone()
    return templates.TemplateResponse(
        request,
        "tutor_session.html",
        {
            "child": child,
            "session": session,
            "messages": history(conn, session_id),
            "stage_title": dialog.STAGE_TITLES[session["stage"]],
            "last_stage": dialog.LAST_STAGE,
            "practice": list(
                conn.execute(
                    "SELECT * FROM practice_item WHERE task_id = ? ORDER BY difficulty",
                    (session["task_id"],),
                )
            ),
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "ask",
            **template_globals(),
        },
    )


def _session_owner(conn: sqlite3.Connection, session_id: int, account: dict) -> int:
    row = conn.execute("SELECT child_id FROM session WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Такого разбора нет.")
    if account["role"] == "child" and account["child_id"] != row["child_id"]:
        raise HTTPException(status_code=404, detail="Такого разбора нет.")
    return int(row["child_id"])


@router.post("/session/{session_id}/hint")
def next_hint(
    session_id: int,
    advance: bool = Form(False),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    hint(conn, session_id, _session_owner(conn, session_id, account), now(), advance=advance)
    return _back_to_session(session_id)


@router.post("/session/{session_id}/say")
def say(
    session_id: int,
    note: str = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Реплика ребёнка: «я не понял про знаменатель», «получилось 15?»."""
    hint(conn, session_id, _session_owner(conn, session_id, account), now(), child_note=note)
    return _back_to_session(session_id)


@router.post("/session/{session_id}/answer")
def submit_answer(
    session_id: int,
    given: str = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    check_answer(conn, session_id, _session_owner(conn, session_id, account), given, now())
    return _back_to_session(session_id)


@router.post("/session/{session_id}/confused")
def confused(
    session_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """«Непонятно» — счётчик для родителя и повод объяснить иначе."""
    child_id = _session_owner(conn, session_id, account)
    mark_confused(conn, session_id, child_id)
    hint(
        conn,
        session_id,
        child_id,
        now(),
        child_note="Мне непонятно. Объясни, пожалуйста, по-другому и проще.",
    )
    return _back_to_session(session_id)


@router.post("/session/{session_id}/finish")
def finish_session(
    session_id: int,
    outcome: str = Form("solved"),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    finish(conn, session_id, _session_owner(conn, session_id, account), outcome, now())
    return _back_to_session(session_id)


@router.post("/session/{session_id}/practice")
def build_practice(
    session_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    child_id = _session_owner(conn, session_id, account)
    session = session_of(conn, session_id, child_id)
    make_practice(conn, session["task_id"], now())
    return _back_to_session(session_id)


@router.get("/child/{child_id}/homework")
def homework_screen(
    request: Request,
    child_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Что задано. Разбор открывается прямо из карточки задания."""
    child = _child_or_404(conn, account, child_id)
    return templates.TemplateResponse(
        request,
        "homework.html",
        {
            "child": child,
            "homework": list_homework(conn, child_id),
            "subjects": list_subjects(conn, child_id),
            "today": now().date().isoformat(),
            "quizzes": list(
                conn.execute(
                    "SELECT q.*, s.name AS subject_name,"
                    " (SELECT COUNT(*) FROM quiz_item WHERE quiz_id = q.id) AS total,"
                    " (SELECT COALESCE(SUM(correct), 0) FROM quiz_item WHERE quiz_id = q.id)"
                    " AS right_ones"
                    " FROM quiz q LEFT JOIN subject s ON s.id = q.subject_id"
                    " WHERE q.child_id = ? ORDER BY q.id DESC LIMIT 5",
                    (child_id,),
                )
            ),
            "standing": standing(conn, child_id, now().date()),
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "homework",
            **template_globals(),
        },
    )


@router.post("/child/{child_id}/homework")
def create_homework(
    child_id: int,
    subject_id: int = Form(...),
    due_date: str = Form(...),
    text: str = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Задание заводит и ребёнок, и родитель — кто первым узнал."""
    _child_or_404(conn, account, child_id)
    add_homework(conn, child_id, subject_id, due_date, text, now())
    return RedirectResponse(
        f"{get_settings().base_path}/child/{child_id}/homework", status_code=303
    )


@router.post("/homework/{homework_id}/status")
def switch_homework(
    homework_id: int,
    child_id: int = Form(...),
    status: str = Form("done"),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    _child_or_404(conn, account, child_id)
    set_homework_status(conn, homework_id, child_id, status)
    return RedirectResponse(
        f"{get_settings().base_path}/child/{child_id}/homework", status_code=303
    )


@router.post("/homework/{homework_id}/discuss")
def discuss_homework(
    homework_id: int,
    child_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Разобрать домашку с помощником: задание становится задачей разбора."""
    _child_or_404(conn, account, child_id)
    row = conn.execute(
        "SELECT text, subject_id FROM homework WHERE id = ? AND child_id = ?",
        (homework_id, child_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Такого задания нет.")

    moment = now()
    task_id = add_task(conn, child_id, row["text"], moment, subject_id=row["subject_id"])
    link_homework_to_task(conn, homework_id, child_id, task_id)
    session_id = start_session(conn, child_id, task_id, moment)
    hint(conn, session_id, child_id, moment)
    return _back_to_session(session_id)


@router.post("/child/{child_id}/quiz")
def create_quiz(
    child_id: int,
    subject_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    _child_or_404(conn, account, child_id)
    quiz_id = make_quiz(conn, child_id, subject_id, now())
    return RedirectResponse(
        f"{get_settings().base_path}/quiz/{quiz_id}", status_code=303
    )


@router.get("/quiz/{quiz_id}")
def quiz_screen(
    request: Request,
    quiz_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    row = conn.execute("SELECT * FROM quiz WHERE id = ?", (quiz_id,)).fetchone()
    if row is None or (
        account["role"] == "child" and account["child_id"] != row["child_id"]
    ):
        raise HTTPException(status_code=404, detail="Такого теста нет.")

    child = conn.execute("SELECT * FROM child WHERE id = ?", (row["child_id"],)).fetchone()
    right_ones, total = quiz_score(conn, quiz_id)
    return templates.TemplateResponse(
        request,
        "quiz.html",
        {
            "child": child,
            "quiz": row,
            "items": quiz_items(conn, quiz_id),
            "right_ones": right_ones,
            "total": total,
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "homework",
            **template_globals(),
        },
    )


@router.post("/quiz/item/{item_id}")
def answer_quiz(
    item_id: int,
    given: str = Form(...),
    quiz_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    row = conn.execute("SELECT child_id FROM quiz WHERE id = ?", (quiz_id,)).fetchone()
    if row is None or (
        account["role"] == "child" and account["child_id"] != row["child_id"]
    ):
        raise HTTPException(status_code=404, detail="Такого теста нет.")
    answer_quiz_item(conn, item_id, row["child_id"], given)
    return RedirectResponse(f"{get_settings().base_path}/quiz/{quiz_id}", status_code=303)


@router.post("/practice/{item_id}")
def answer_one(
    item_id: int,
    given: str = Form(...),
    session_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    answer_practice(conn, item_id, _session_owner(conn, session_id, account), given)
    return _back_to_session(session_id)
