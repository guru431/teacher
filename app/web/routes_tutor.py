"""Разбор задачи — то, ради чего сервис затевался.

Ребёнок приносит задачу, помощник ведёт его лестницей подсказок и ни на одной
ступени не называет ответ. Экран без единой строки JavaScript: каждая кнопка —
обычная форма, ответ — 303 на тот же разбор. Поток ответа по мере генерации
(SSE) сюда не завозится намеренно: подсказка короткая, а ради неё пришлось бы
заводить скрипты на странице, которых нет во всём проекте.
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.clock import now, today as local_today
from app.config import get_settings
from app.errors import Invalid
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
    add_attachment,
    attachments_of,
    drop_original,
    keep_original,
    kind_of,
    read_document,
    read_task_from_photo,
    retention_of,
    store_upload,
    transcribe,
)
from app.tutor.store import (
    PRACTICE_ATTEMPTS_MAX,
    TASK_TEXT_MAX,
    add_task,
    answer_practice,
    check_answer,
    finish,
    hint,
    history,
    make_practice,
    mark_confused,
    recent_sessions,
    reopen_with_parent,
    session_of,
    solve,
    start_session,
)
from app.validation import clean_multiline_text, clip_text
from app.web.auth import current_account, require_parent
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
    text: str = Form(""),
    subject_id: int | None = Form(None),
    files: list[UploadFile] = File(default=[]),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Задача ребёнка: текст и любые вложения — одной формой.

    Способ ввода не выбор, а то, чем удобнее в эту минуту, поэтому поле одно,
    а фотография, запись голоса и документ прикладываются к нему как вложения.
    Вложений может быть несколько и разных: страница учебника, снимок тетради
    и присланный в чате PDF — всё про одну задачу.

    Ответ сюда не вводится: его знает не ребёнок, а учебник.

    Ручка синхронная (`def`, не `async def`) намеренно. Внутри — запись файла,
    Whisper с ожиданием до трёх минут, vision до полутора и подсказка ещё до
    полутора; в цикле событий этот код останавливал бы ВСЕ запросы разом:
    пока распознаётся фото одного ребёнка, у второго не открывалась карточка,
    а `/ready` не отвечал монитору — ложный алерт при живом сервисе.
    Синхронную ручку FastAPI сам уводит в пул потоков.
    """
    _child_or_404(conn, account, child_id)
    moment = now()
    sent = [item for item in files if item is not None and item.filename]

    if not sent and not text.strip():
        raise Invalid(
            "Расскажи задачу: напиши её, сфотографируй, продиктуй или приложи файл."
        )
    # Длина набранного поля известна до всякого распознавания — на ней и
    # отказываем. Всё остальное (страница PDF, расшифровка) обрезается ниже:
    # отказывать после того, как модель отработала, а оригинал удалён, — значит
    # терять и вложение, и работу.
    if len(text.strip()) > TASK_TEXT_MAX:
        raise Invalid(f"Задача длиннее {TASK_TEXT_MAX} знаков — оставь только условие.")

    # Вложения читаются ДО создания задачи: если файл не распознался, задача не
    # заводится вовсе, а ребёнок видит, что именно не вышло.
    pieces = [_read_upload(conn, item) for item in sent]
    # Текст из поля и из каждого вложения — одно условие: страница учебника,
    # снимок тетради и присланный файл рассказывают про одну и ту же задачу.
    condition = clip_text(
        "\n\n".join([text.strip()] + [piece.text for piece in pieces]),
        max_length=TASK_TEXT_MAX,
    )
    source = "text" if text.strip() or not pieces else pieces[0].kind_as_source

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
        condition,
        moment,
        subject_id=subject_id,
        chapter_id=chapter["id"] if chapter else None,
        source=source,
    )
    if any(piece.path for piece in pieces):
        conn.execute("UPDATE task SET original_kept = 1 WHERE id = ?", (task_id,))
        conn.commit()
    for piece in pieces:
        add_attachment(
            conn,
            task_id,
            kind=piece.kind,
            filename=piece.filename,
            text=piece.text,
            path=piece.path,
            moment=moment,
        )

    # Набранную текстом задачу подтверждать не в чем — она такая, какой её
    # написали. А вот прочитанное моделью показывается ДО разбора: если
    # vision прочла «36» вместо «38» или потеряла вторую строку, ребёнок
    # узнавал об этом из подсказки по неверному условию, и исправить его было
    # негде — только заводить задачу заново и ждать распознавание ещё раз.
    if pieces:
        return RedirectResponse(
            f"{get_settings().base_path}/task/{task_id}", status_code=303
        )
    return _begin(conn, child_id, task_id, moment)


def _begin(
    conn: sqlite3.Connection, child_id: int, task_id: int, moment
) -> RedirectResponse:
    """Начать разбор: найти эталон, открыть сессию, дать первую подсказку.

    Эталон ищется до первой подсказки и отдельной ролью. В контекст диалога он
    не попадает — это по-прежнему главная защита, — но без него не работает
    ничего из того, что на нём держится: «Проверить» молчала, разбор нельзя
    было закончить решённым, а страж сводился к поиску слова «ответ» рядом с
    числом.
    """
    solve(conn, task_id)
    session_id = start_session(conn, child_id, task_id, moment)
    hint(conn, session_id, child_id, moment)
    return _back_to_session(session_id)


@router.get("/task/{task_id}")
def confirm_task(
    request: Request,
    task_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """«Вот что я прочитал — так?» Черновик условия до первого вызова модели."""
    task = _own_task(conn, task_id, account)
    child = conn.execute("SELECT * FROM child WHERE id = ?", (task["child_id"],)).fetchone()
    return templates.TemplateResponse(
        request,
        "tutor_confirm.html",
        {
            "child": child,
            "task": task,
            "attachments": attachments_of(conn, task_id),
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "ask",
            **template_globals(),
        },
    )


@router.post("/task/{task_id}/start")
def start_after_confirm(
    task_id: int,
    text: str = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Исправленное условие — и разбор начинается. Распознавание не повторяется."""
    task = _own_task(conn, task_id, account)
    if conn.execute("SELECT 1 FROM session WHERE task_id = ?", (task_id,)).fetchone():
        raise Invalid("Разбор этой задачи уже начат.")

    conn.execute(
        "UPDATE task SET text = ? WHERE id = ?",
        (
            clean_multiline_text(
                clip_text(text, max_length=TASK_TEXT_MAX),
                field="Задача",
                max_length=TASK_TEXT_MAX,
            ),
            task_id,
        ),
    )
    conn.commit()
    return _begin(conn, task["child_id"], task_id, now())


def _own_task(conn: sqlite3.Connection, task_id: int, account: dict) -> sqlite3.Row:
    task = conn.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise HTTPException(status_code=404, detail="Такой задачи нет.")
    if account["role"] == "child" and account["child_id"] != task["child_id"]:
        raise HTTPException(status_code=404, detail="Такой задачи нет.")
    return task


@dataclass(frozen=True)
class _Piece:
    """Распознанное вложение: что прочитали и остался ли оригинал."""

    kind: str
    filename: str
    text: str
    path: str | None

    @property
    def kind_as_source(self) -> str:
        return {"image": "photo", "audio": "voice"}.get(self.kind, "text")


def _read_upload(conn: sqlite3.Connection, file: UploadFile) -> _Piece:
    """Прочитать вложение тем, чем положено его виду.

    Снимок читает модель на storage-host, запись — Whisper там же, документ
    разбирается без модели вовсе. Наружу не уходит ничего.

    Файл ложится на локальный диск рядом с базой, а не сразу на шару: при
    настройке по умолчанию он живёт секунды, и писать его по CIFS только затем,
    чтобы тут же удалить, — это две сетевые операции впустую в запросном пути
    ребёнка. На шару переезжает только то, что родитель попросил сохранить.

    Оригинал снимка и документа удаляется сразу, если родитель не попросил
    обратного; запись голоса удаляется всегда — так обещано в
    docs/data-lifecycle.md.
    """
    name = file.filename or ""
    kind = kind_of(name)
    staging = get_settings().db_path.parent / "incoming"
    saved = store_upload(file.file.read(), name, staging, kind=kind)

    if kind == "audio":
        try:
            return _Piece("audio", name, transcribe(saved), None)
        finally:
            drop_original(saved)

    try:
        text = read_task_from_photo(conn, saved) if kind == "image" else read_document(saved)
    except Exception:
        drop_original(saved)
        raise

    if retention_of(conn).keep_originals:
        return _Piece(kind, name, text, keep_original(saved, get_settings().files_root, kind))
    drop_original(saved)
    return _Piece(kind, name, text, None)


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
            "practice_attempts_max": PRACTICE_ATTEMPTS_MAX,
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
    """Закончить разбор. `solved` без сверки — самооценка ребёнка.

    Такая кнопка нужна и при работающем solver: эталон бывает не найден
    (модель не ответила, задача не решается однозначно), а без «решено» разбор
    висел бы «в работе» вечно — вместе с серией дней, очками и семейной целью,
    которые считаются по решённым.
    """
    finish(conn, session_id, _session_owner(conn, session_id, account), outcome, now())
    return _back_to_session(session_id)


@router.post("/session/{session_id}/reply")
def parent_reply(
    session_id: int,
    note: str = Form(...),
    account: dict = Depends(require_parent),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Реплика взрослого прямо в разбор — и разбор снова открыт.

    «Я совсем застрял — позвать взрослого» до сих пор было тупиком с надписью:
    разбор закрывался с исходом `gave_up`, и продолжить его не мог никто —
    ни ребёнок, ни родитель. Взрослый, подошедший через час, видел историю и
    не мог в неё ничего добавить.
    """
    row = conn.execute("SELECT child_id FROM session WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Такого разбора нет.")
    reopen_with_parent(conn, session_id, row["child_id"], note, now())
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
            "today": local_today().isoformat(),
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
            "standing": standing(conn, child_id, local_today()),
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
    answer_quiz_item(conn, item_id, row["child_id"], given, local_today())
    return RedirectResponse(f"{get_settings().base_path}/quiz/{quiz_id}", status_code=303)


@router.post("/practice/{item_id}")
def answer_one(
    item_id: int,
    given: str = Form(...),
    session_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    answer_practice(conn, item_id, _session_owner(conn, session_id, account), given, local_today())
    return _back_to_session(session_id)
