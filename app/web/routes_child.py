import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.profile.store import list_children, list_subjects, view_classes
from app.textbooks.store import get_current_chapter, list_chapters, list_textbooks
from app.web.auth import current_account
from app.web.deps import get_conn, template_globals

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()


@router.get("/")
def home_screen(
    request: Request,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    # Ребёнку список не показываем: он идёт сразу к себе.
    if account["role"] == "child":
        return RedirectResponse(
            f"{get_settings().base_path}/child/{account['child_id']}", status_code=303
        )
    return templates.TemplateResponse(
        request,
        "children.html",
        {
            "children": list_children(conn),
            "authenticated": True,
            "is_parent": True,
            "active_page": "home",
            **template_globals(),
        },
    )


@router.get("/child/{child_id}")
def child_card(
    request: Request,
    child_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    # 404, а не 403: 403 подтвердил бы, что такой ребёнок существует.
    if account["role"] == "child" and account["child_id"] != child_id:
        raise HTTPException(status_code=404, detail="Такой карточки нет.")

    child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
    if child is None:
        raise HTTPException(status_code=404, detail="Такой карточки нет.")

    subjects = list_subjects(conn, child_id)
    textbooks = {row["id"]: list_textbooks(conn, row["id"]) for row in subjects}
    current = {
        book["id"]: get_current_chapter(conn, book["id"])
        for books in textbooks.values()
        for book in books
    }
    # Главы нужны только родителю — для выбора текущей прямо здесь. Ребёнку их
    # список не показывается и не запрашивается.
    chapters = (
        {
            book["id"]: list_chapters(conn, book["id"])
            for books in textbooks.values()
            for book in books
        }
        if account["role"] == "parent"
        else {}
    )
    return templates.TemplateResponse(
        request,
        "child_card.html",
        {
            "child": child,
            "subjects": subjects,
            "textbooks": textbooks,
            "current": current,
            "chapters": chapters,
            # Карточку открывают и ребёнок, и родитель, а вид задан ребёнком:
            # родитель должен видеть ровно тот экран, который настроил.
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "child",
            **template_globals(),
        },
    )
