import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.accounts import create_account, set_password
from app.clock import now
from app.config import get_settings
from app.health import BACKUP_MAX_AGE_HOURS, backup_state, readiness_problems
from app.profile.store import (
    add_child,
    add_subject,
    add_teacher,
    list_children,
    set_child_view,
)
from app.textbooks.store import add_chapter, add_textbook, set_current_chapter
from app.web.auth import require_parent
from app.web.deps import MIGRATIONS, get_conn, template_globals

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
    children = list_children(conn)
    accounts = list(
        conn.execute(
            "SELECT a.id, a.login, a.role, a.child_id, a.created_at,"
            " c.name AS child_name"
            " FROM account a LEFT JOIN child c ON c.id = a.child_id"
            " ORDER BY a.id"
        )
    )
    teachers = list(conn.execute("SELECT id, full_name FROM teacher ORDER BY full_name"))
    subjects = list(
        conn.execute(
            "SELECT s.id, s.name, s.year, c.name AS child_name"
            " FROM subject s JOIN child c ON c.id = s.child_id"
            " ORDER BY c.id, s.name"
        )
    )
    textbooks = list(
        conn.execute(
            "SELECT b.id, b.title, s.name AS subject_name, c.name AS child_name"
            " FROM textbook b"
            " JOIN subject s ON s.id = b.subject_id"
            " JOIN child c ON c.id = s.child_id"
            " ORDER BY c.id, s.name, b.title"
        )
    )
    chapters = list(
        conn.execute(
            "SELECT ch.id, ch.title, ch.number, ch.textbook_id, ch.is_current,"
            " b.title AS textbook_title"
            " FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
            " ORDER BY b.id, ch.id"
        )
    )
    return templates.TemplateResponse(
        request,
        "parent_children.html",
        {
            "children": children,
            "accounts": accounts,
            "teachers": teachers,
            "subjects": subjects,
            "textbooks": textbooks,
            "chapters": chapters,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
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
    edition: str | None = Form(None),
    year: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_textbook(conn, subject_id, title, authors, edition, year)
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
    create_account(conn, login, password, role="child", child_id=child_id, now=now())
    return _back_to_parent_page()


@router.post("/accounts/password")
def change_account_password(
    account_id: int = Form(...),
    password: str = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Смена пароля обрывает все прежние сессии этой учётной записи."""
    set_password(conn, account_id, password)
    return _back_to_parent_page()


@router.post("/children/view")
def change_child_view(
    child_id: int = Form(...),
    ui_profile: str = Form("auto"),
    text_scale: str = Form("normal"),
    high_contrast: bool = Form(False),
    reduce_motion: bool = Form(False),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    set_child_view(
        conn,
        child_id,
        ui_profile=ui_profile,
        text_scale=text_scale,
        high_contrast=high_contrast,
        reduce_motion=reduce_motion,
    )
    return _back_to_parent_page()


@router.get("/system")
def system_screen(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """«Что сейчас с сервисом» человеческим языком, без ключей и путей.

    Семья должна понимать, почему что-то работает иначе, а владелец — замечать
    протухшую резервную копию раньше, чем она понадобится.
    """
    settings = get_settings()
    moment = now()
    problems = readiness_problems(
        settings.db_path,
        settings.files_root,
        MIGRATIONS,
        backup_dir=settings.backup_dir,
        moment=moment,
    )
    applied = list(
        conn.execute("SELECT name, applied_at FROM schema_migrations ORDER BY name")
    )
    # Каталог копий — на CIFS: читается пробой с ограниченным ожиданием, а не
    # голым glob'ом. Зависшая шара сделала бы неоткрываемым весь экран.
    state = backup_state(settings.backup_dir, moment)
    backup_count, backup_age = state if state is not None else (0, None)

    return templates.TemplateResponse(
        request,
        "parent_system.html",
        {
            "problems": problems,
            "migrations": applied,
            "backup_count": backup_count,
            "backup_age_hours": backup_age,
            # Порог один и тот же для экрана и для /ready: иначе «Система»
            # показывала бы зелёное там, где монитор уже отдаёт 503.
            "backup_max_age_hours": BACKUP_MAX_AGE_HOURS,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
    )


@router.post("/chapters/current")
def mark_current_chapter(
    textbook_id: int | None = Form(None),
    chapter_id: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    # Проверку пары идентификаторов делает сам store: там же, где изменение,
    # иначе прямой вызов функции обходит её.
    set_current_chapter(conn, textbook_id, chapter_id)
    return _back_to_parent_page()
