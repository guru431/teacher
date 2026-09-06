import sqlite3
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.accounts import create_account, end_all_sessions, set_login, set_password
from app.clock import now
from app.config import get_settings
from app.deletion import delete_record, describe_deletion, last_parent_account
from app.errors import Invalid
from app.health import BACKUP_MAX_AGE_HOURS, backup_state, readiness_problems
from app.profile.store import (
    add_child,
    add_subject,
    add_teacher,
    list_children,
    list_subjects,
    school_year_of,
    school_year_plan,
    set_child_view,
    start_school_year,
    update_child,
    update_subject,
    update_teacher,
)
from app.schedule.store import (
    WEEKDAY_NAMES,
    add_lesson,
    add_period,
    add_slot,
    cancel_lesson,
    list_overrides,
    list_periods,
    list_slots,
    move_lesson,
    update_period,
    update_slot,
)
from app.textbooks.store import (
    add_chapter,
    add_textbook,
    clear_current_chapter,
    set_current_chapter,
    update_chapter,
    update_textbook,
)
from app.web.auth import issue_session, require_parent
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


def _back_to_child(child_id: int | None) -> RedirectResponse:
    """Отметку текущей главы ставят из карточки ребёнка — туда и возвращаемся.

    Это единственное действие, которое родитель делает каждую неделю, и уводить
    его после каждой отметки на экран первичной настройки незачем. Номер ребёнка
    приходит формой; без него (форма на экране настроек) — обычный возврат.
    """
    if child_id is None:
        return _back_to_parent_page()
    return RedirectResponse(
        f"{get_settings().base_path}/child/{child_id}", status_code=303
    )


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
    teachers = list(
        conn.execute("SELECT id, full_name, short_name FROM teacher ORDER BY full_name")
    )
    subjects = list(
        conn.execute(
            "SELECT s.id, s.name, s.year, s.teacher_id, c.name AS child_name"
            " FROM subject s JOIN child c ON c.id = s.child_id"
            " ORDER BY c.id, s.name"
        )
    )
    textbooks = list(
        conn.execute(
            "SELECT b.id, b.title, b.authors, b.edition, b.year,"
            " s.name AS subject_name, c.name AS child_name"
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
            # Год подставляется из часов, а не зашит в шаблон: «2026» неверно с
            # января и двусмысленно в мае (2026/27 или 2025/26?).
            "school_year": school_year_of(now()),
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
    login: str = Form(...),
    password: str = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Ученик заводится сразу со своим входом — это одна запись, а не две."""
    add_child(conn, name, grade, login=login, password=password, now=now())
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


# Правка записей. Родительский раздел раньше умел только добавлять: опечатка в
# имени, неверный класс, не тот учитель у предмета — навсегда, чинилось только
# SQL по ssh. Ребёнок у предмета и предмет у учебника при правке не меняются:
# это перенос вместе с потомками, другая операция.
@router.post("/children/edit")
def edit_child(
    child_id: int = Form(...),
    name: str = Form(...),
    grade: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_child(conn, child_id, name, grade)
    return _back_to_parent_page()


@router.post("/teachers/edit")
def edit_teacher(
    teacher_id: int = Form(...),
    full_name: str = Form(...),
    short_name: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_teacher(conn, teacher_id, full_name, short_name)
    return _back_to_parent_page()


@router.post("/subjects/edit")
def edit_subject(
    subject_id: int = Form(...),
    name: str = Form(...),
    year: int = Form(...),
    teacher_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_subject(conn, subject_id, name, year, teacher_id)
    return _back_to_parent_page()


@router.post("/textbooks/edit")
def edit_textbook(
    textbook_id: int = Form(...),
    title: str = Form(...),
    authors: str | None = Form(None),
    edition: str | None = Form(None),
    year: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_textbook(conn, textbook_id, title, authors, edition, year)
    return _back_to_parent_page()


@router.post("/chapters/edit")
def edit_chapter(
    chapter_id: int = Form(...),
    title: str = Form(...),
    number: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_chapter(conn, chapter_id, title, number)
    return _back_to_parent_page()


@router.post("/accounts/login")
def edit_account_login(
    account_id: int = Form(...),
    login: str = Form(...),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Логин правится отдельно от пароля: смена пароля обрывает сессии, смена
    логина — нет, и объединять их значило бы выбрасывать ребёнка с планшета
    из-за исправленной опечатки.

    `child_id` присылает форма из карточки ученика — туда и возвращаемся:
    вход ученика правят там, где видно, чей он."""
    set_login(conn, account_id, login)
    return _back_to_child(child_id)


@router.get("/delete/{kind}/{record_id}")
def confirm_deletion(
    request: Request,
    kind: str,
    record_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Отдельный экран, а не подтверждение в браузере: JavaScript'а на страницах
    нет вовсе, а перечислить, что уйдёт вместе с записью, всё равно нужно."""
    described, title, losses = describe_deletion(conn, kind, record_id)
    return templates.TemplateResponse(
        request,
        "parent_delete.html",
        {
            "kind": kind,
            "record_id": record_id,
            "what": described.what,
            "title": title,
            "losses": losses,
            "last_parent": kind == "account" and last_parent_account(conn, record_id),
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
    )


@router.post("/delete/{kind}/{record_id}")
def delete_entity(
    kind: str,
    record_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    # Запрет на удаление последнего родительского входа держит сам store, в одной
    # транзакции с удалением; экран подтверждения только предупреждает заранее.
    delete_record(conn, kind, record_id)
    return _back_to_parent_page()


@router.post("/accounts")
def create_login(
    login: str = Form(...),
    password: str = Form(...),
    role: str = Form("child"),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Входы заводит родитель — и детские, и второй родительский.

    Первая, родительская, по-прежнему создаётся командой на сервере: до неё
    войти в интерфейс некому. А вот второй родитель или бабушка раньше
    заводились тоже только по ssh, хотя база и тест
    `test_parents_have_no_child_and_do_not_collide` вторую родительскую запись
    допускали с самого начала — не умела этого только форма.

    Ученик выбирается только для детской роли: у родителя `child_id` пуст, и
    это держит сама схема (`CHECK ((role = 'child') = (child_id IS NOT NULL))`).
    """
    if role == "child" and child_id is None:
        raise Invalid("Выберите ученика — детский вход всегда чей-то.")
    create_account(
        conn,
        login,
        password,
        role=role,
        child_id=child_id if role == "child" else None,
        now=now(),
    )
    # Детский вход заводится теперь только из карточки ученика — туда и назад.
    return _back_to_child(child_id if role == "child" else None)


@router.post("/accounts/end-sessions")
def end_account_sessions(
    account_id: int = Form(...),
    child_id: int | None = Form(None),
    account: dict = Depends(require_parent),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """«Выйти на всех устройствах» — отзыв доступа без нового пароля.

    Свой собственный вход тоже можно завершить (потерян телефон), поэтому
    cookie того, кто нажал, переиздаётся здесь же — иначе родитель выходил бы
    вместе с потерянным устройством.
    """
    end_all_sessions(conn, account_id)
    response = _back_to_child(child_id)
    if account_id == account["id"]:
        updated = conn.execute(
            "SELECT * FROM account WHERE id = ?", (account_id,)
        ).fetchone()
        issue_session(response, updated)
    return response


@router.post("/accounts/password")
def change_account_password(
    account_id: int = Form(...),
    password: str = Form(...),
    child_id: int | None = Form(None),
    account: dict = Depends(require_parent),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Смена пароля обрывает все прежние сессии этой учётной записи.

    Включая ту, из которой её и сменили: отпечаток пароля в cookie перестаёт
    сходиться с записью. Поэтому родителю, сменившему пароль себе, cookie
    переиздаётся тем же ответом — иначе он отправлялся на форму входа прямо с
    экрана настроек, а на планшете в режиме приложения ещё и без очевидного
    пути к ней.
    """
    set_password(conn, account_id, password)
    response = _back_to_child(child_id)
    if account_id == account["id"]:
        updated = conn.execute(
            "SELECT * FROM account WHERE id = ?", (account_id,)
        ).fetchone()
        issue_session(response, updated)
    return response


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


@router.get("/school-year")
def school_year_screen(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Что произойдёт при переходе на новый учебный год — до нажатия.

    Операция необратимая (класс каждого ребёнка +1), поэтому у неё свой экран со
    списком, а не кнопка среди форм добавления.
    """
    plan = school_year_plan(conn, school_year_of(now()))
    return templates.TemplateResponse(
        request,
        "parent_school_year.html",
        {
            "plan": plan,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
    )


@router.post("/school-year")
def begin_school_year(
    copy_subjects: bool = Form(False),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    start_school_year(conn, school_year_of(now()), now(), copy_subjects=copy_subjects)
    return _back_to_parent_page()


@router.get("/system")
def system_screen(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """«Что сейчас с сервисом» человеческим языком, без ключей и путей.

    Семья должна понимать, почему что-то работает иначе, а владелец — замечать
    протухшую резервную копию раньше, чем она понадобится.
    """
    settings = get_settings()
    # Каталог копий — на CIFS: читается пробой с ограниченным ожиданием, а не
    # голым glob'ом. Зависшая шара сделала бы неоткрываемым весь экран. Читается
    # ровно один раз: и контур `backup`, и счётчик на экране считаются отсюда.
    state = backup_state(settings.backup_dir, now())
    backup_count, backup_age = state if state is not None else (0, None)
    problems = readiness_problems(
        settings.db_path,
        settings.files_root,
        MIGRATIONS,
        backup=state,
    )
    applied = list(
        conn.execute("SELECT name, applied_at FROM schema_migrations ORDER BY name")
    )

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


def _back_to_schedule() -> RedirectResponse:
    return RedirectResponse(get_settings().base_path + "/parent/schedule", status_code=303)


@router.get("/schedule")
def schedule_screen(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Сетка расписания и разовые изменения — по ребёнку и периоду.

    Отдельный экран, а не блок на «Что уже настроено»: там формы заводят
    справочники раз в год, а сюда родитель заходит с сентябрьским листком из
    школы и вбивает три десятка уроков подряд.
    """
    today = now().date()
    children = []
    for child in list_children(conn):
        periods = []
        for period in list_periods(conn, child["id"]):
            periods.append(
                {
                    "row": period,
                    "slots": list_slots(conn, period["id"]),
                    "current": period["date_from"] <= today.isoformat() <= period["date_to"],
                }
            )
        children.append(
            {
                "row": child,
                "periods": periods,
                "subjects": list_subjects(conn, child["id"]),
                # Изменения показываются от сегодняшнего дня и на год вперёд:
                # прошлогодние отмены родителю не нужны, а список рос бы вечно.
                # Год отсчитывается в сутках, а не `replace(year=…)`: 29 февраля
                # такой подменой падает с ValueError.
                "overrides": list_overrides(
                    conn, child["id"], today, today + timedelta(days=365)
                ),
            }
        )
    return templates.TemplateResponse(
        request,
        "parent_schedule.html",
        {
            "children": children,
            "teachers": list(
                conn.execute("SELECT id, full_name FROM teacher ORDER BY full_name")
            ),
            "weekdays": list(enumerate(WEEKDAY_NAMES, start=1)),
            "today": today.isoformat(),
            "authenticated": True,
            "is_parent": True,
            "active_page": "schedule",
            **template_globals(),
        },
    )


@router.post("/schedule/periods")
def create_period(
    child_id: int = Form(...),
    name: str = Form(...),
    date_from: str = Form(...),
    date_to: str = Form(...),
    parity_anchor_date: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_period(conn, child_id, name, date_from, date_to, parity_anchor_date or None)
    return _back_to_schedule()


@router.post("/schedule/periods/edit")
def edit_period(
    period_id: int = Form(...),
    name: str = Form(...),
    date_from: str = Form(...),
    date_to: str = Form(...),
    parity_anchor_date: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_period(conn, period_id, name, date_from, date_to, parity_anchor_date or None)
    return _back_to_schedule()


@router.post("/schedule/slots")
def create_slot(
    period_id: int = Form(...),
    weekday: int = Form(...),
    lesson_no: int = Form(...),
    subject_id: int = Form(...),
    teacher_id: int | None = Form(None),
    time_from: str | None = Form(None),
    time_to: str | None = Form(None),
    week_parity: str = Form("every"),
    room: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_slot(
        conn,
        period_id,
        weekday,
        lesson_no,
        subject_id,
        teacher_id=teacher_id,
        time_from=time_from,
        time_to=time_to,
        week_parity=week_parity,
        room=room,
    )
    return _back_to_schedule()


@router.post("/schedule/slots/edit")
def edit_slot(
    slot_id: int = Form(...),
    weekday: int = Form(...),
    lesson_no: int = Form(...),
    subject_id: int = Form(...),
    teacher_id: int | None = Form(None),
    time_from: str | None = Form(None),
    time_to: str | None = Form(None),
    week_parity: str = Form("every"),
    room: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_slot(
        conn,
        slot_id,
        weekday,
        lesson_no,
        subject_id,
        teacher_id=teacher_id,
        time_from=time_from,
        time_to=time_to,
        week_parity=week_parity,
        room=room,
    )
    return _back_to_schedule()


@router.post("/schedule/cancel")
def cancel_one_lesson(
    child_id: int = Form(...),
    slot_id: int = Form(...),
    day: str = Form(...),
    note: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    cancel_lesson(conn, child_id, slot_id, day, note)
    return _back_to_schedule()


@router.post("/schedule/move")
def move_one_lesson(
    child_id: int = Form(...),
    slot_id: int = Form(...),
    day: str = Form(...),
    new_date: str | None = Form(None),
    new_lesson_no: int | None = Form(None),
    new_time_from: str | None = Form(None),
    new_time_to: str | None = Form(None),
    new_room: str | None = Form(None),
    note: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    move_lesson(
        conn,
        child_id,
        slot_id,
        day,
        new_date=new_date or None,
        new_lesson_no=new_lesson_no,
        new_time_from=new_time_from,
        new_time_to=new_time_to,
        new_room=new_room,
        note=note,
    )
    return _back_to_schedule()


@router.post("/schedule/add")
def add_one_lesson(
    child_id: int = Form(...),
    day: str = Form(...),
    new_subject_id: int = Form(...),
    new_lesson_no: int = Form(...),
    new_teacher_id: int | None = Form(None),
    new_time_from: str | None = Form(None),
    new_time_to: str | None = Form(None),
    new_room: str | None = Form(None),
    note: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_lesson(
        conn,
        child_id,
        day,
        new_subject_id=new_subject_id,
        new_lesson_no=new_lesson_no,
        new_teacher_id=new_teacher_id,
        new_time_from=new_time_from,
        new_time_to=new_time_to,
        new_room=new_room,
        note=note,
    )
    return _back_to_schedule()


@router.post("/chapters/current")
def mark_current_chapter(
    textbook_id: int | None = Form(None),
    chapter_id: int = Form(...),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    # Проверку пары идентификаторов делает сам store: там же, где изменение,
    # иначе прямой вызов функции обходит её.
    set_current_chapter(conn, textbook_id, chapter_id)
    return _back_to_child(child_id)


@router.post("/chapters/current/clear")
def clear_chapter_mark(
    textbook_id: int = Form(...),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Летом и между темами верного ответа на «что проходим сейчас» нет."""
    clear_current_chapter(conn, textbook_id)
    return _back_to_child(child_id)
