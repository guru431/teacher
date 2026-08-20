import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.accounts import create_account, list_accounts, set_password
from app.clock import now
from app.config import get_settings
from app.profile.store import add_child, add_subject, add_teacher, list_children
from app.textbooks.store import add_chapter, add_textbook, set_current_chapter
from app.web.auth import require_parent
from app.web.deps import get_conn, template_globals

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter(prefix="/parent", dependencies=[Depends(require_parent)])


def _back_to_parent_page() -> RedirectResponse:
    """Post/Redirect/Get: формы отправляет браузер, и тело ответа он покажет как есть.

    Возвращать {"id": 3} значит показывать человеку JSON вместо страницы, а
    обновление такой страницы отправляет форму повторно. 303 переводит переход
    в GET и возвращает на раздел, где виден результат — новый ребёнок в списке.
    """
    return RedirectResponse(get_settings().base_path + "/parent/children", status_code=303)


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
) -> RedirectResponse:
    add_child(conn, name, grade)
    return _back_to_parent_page()


@router.post("/teachers")
def create_teacher(
    full_name: str = Form(...),
    short_name: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_teacher(conn, full_name, short_name)
    return _back_to_parent_page()


@router.post("/subjects")
def create_subject(
    child_id: int = Form(...),
    name: str = Form(...),
    year: int = Form(...),
    teacher_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_subject(conn, child_id, name, year, teacher_id)
    return _back_to_parent_page()


@router.post("/textbooks")
def create_textbook(
    subject_id: int = Form(...),
    title: str = Form(...),
    authors: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_textbook(conn, subject_id, title, authors)
    return _back_to_parent_page()


@router.post("/chapters")
def create_chapter(
    textbook_id: int = Form(...),
    title: str = Form(...),
    number: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_chapter(conn, textbook_id, title, number)
    return _back_to_parent_page()


@router.post("/accounts")
def create_child_account(
    login: str = Form(...),
    password: str = Form(...),
    child_id: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Учётные записи детей заводит родитель. Первая, родительская, — из CLI."""
    if len(password) < 4:
        raise HTTPException(status_code=400, detail="слишком короткий пароль")
    create_account(conn, login, password, role="child", child_id=child_id, now=now())
    return _back_to_parent_page()


@router.post("/accounts/password")
def change_account_password(
    account_id: int = Form(...),
    password: str = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Смена пароля обрывает все прежние сессии этой учётной записи."""
    if len(password) < 4:
        raise HTTPException(status_code=400, detail="слишком короткий пароль")
    set_password(conn, account_id, password)
    return _back_to_parent_page()


@router.post("/chapters/current")
def mark_current_chapter(
    textbook_id: int = Form(...),
    chapter_id: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    set_current_chapter(conn, textbook_id, chapter_id)
    return _back_to_parent_page()
