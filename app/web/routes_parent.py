import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.templating import Jinja2Templates

from app.accounts import create_account, list_accounts, set_password
from app.clock import now
from app.profile.store import add_child, add_subject, add_teacher, list_children
from app.textbooks.store import add_chapter, add_textbook, set_current_chapter
from app.web.auth import require_parent
from app.web.deps import get_conn, template_globals

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter(prefix="/parent", dependencies=[Depends(require_parent)])


@router.get("/children")
def parent_screen(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    return templates.TemplateResponse(
        request,
        "parent_children.html",
        {
            "children": list_children(conn),
            "accounts": list_accounts(conn),
            **template_globals(),
        },
    )


@router.post("/children")
def create_child(
    name: str = Form(...),
    grade: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, int]:
    return {"id": add_child(conn, name, grade)}


@router.post("/teachers")
def create_teacher(
    full_name: str = Form(...),
    short_name: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, int]:
    return {"id": add_teacher(conn, full_name, short_name)}


@router.post("/subjects")
def create_subject(
    child_id: int = Form(...),
    name: str = Form(...),
    year: int = Form(...),
    teacher_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, int]:
    return {"id": add_subject(conn, child_id, name, year, teacher_id)}


@router.post("/textbooks")
def create_textbook(
    subject_id: int = Form(...),
    title: str = Form(...),
    authors: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, int]:
    return {"id": add_textbook(conn, subject_id, title, authors)}


@router.post("/chapters")
def create_chapter(
    textbook_id: int = Form(...),
    title: str = Form(...),
    number: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, int]:
    return {"id": add_chapter(conn, textbook_id, title, number)}


@router.post("/accounts")
def create_child_account(
    login: str = Form(...),
    password: str = Form(...),
    child_id: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, int]:
    """Учётные записи детей заводит родитель. Первая, родительская, — из CLI."""
    if len(password) < 4:
        raise HTTPException(status_code=400, detail="слишком короткий пароль")
    return {
        "id": create_account(
            conn, login, password, role="child", child_id=child_id, now=now()
        )
    }


@router.post("/accounts/password")
def change_account_password(
    account_id: int = Form(...),
    password: str = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, str]:
    """Смена пароля обрывает все прежние сессии этой учётной записи."""
    if len(password) < 4:
        raise HTTPException(status_code=400, detail="слишком короткий пароль")
    set_password(conn, account_id, password)
    return {"status": "ok"}


@router.post("/chapters/current")
def mark_current_chapter(
    textbook_id: int = Form(...),
    chapter_id: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, str]:
    set_current_chapter(conn, textbook_id, chapter_id)
    return {"status": "ok"}
