import json
import re
import sqlite3
import tempfile
from datetime import date, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app.accounts import create_account, end_all_sessions, set_login, set_password
from app.backup import DEFAULT_KEEP_DAYS
from app.books.search import (
    COMPANION_WORDS,
    attach_companion_parts,
    attach_from_url,
    find,
    find_companion,
    is_public_url,
    look_at,
)
from app.clock import local_date, now, today as local_today
from app.config import get_settings
from app.deletion import (
    DeletionChanged,
    delete_record,
    deletion_preview,
    last_parent_account,
    pending_erasures,
    record_identity,
)
from app.errors import Conflict, Invalid, NotFound
from app.features import note, states
from app.health import BACKUP_MAX_AGE_HOURS, backup_state, readiness_problems
from app.llm import budget_status
from app.profile.store import (
    active_year,
    add_child,
    add_subject,
    add_teacher,
    list_children,
    list_subjects,
    school_year_of,
    school_year_plan,
    set_active_year,
    set_child_view,
    subject_years,
    start_school_year,
    update_child,
    update_subject,
    update_teacher,
)
from app.schedule.store import (
    MARK_KINDS,
    PARITY_NAMES,
    WEEKDAY_NAMES,
    add_lesson,
    add_mark,
    add_period,
    add_slot,
    cancel_lesson,
    copy_period,
    list_marks,
    list_overrides,
    list_periods,
    list_slots,
    move_lesson,
    update_mark,
    update_period,
    update_slot,
)
from app.textbooks.store import (
    PARSE_ERRORS,
    add_chapter,
    companion_state,
    compare_outlines,
    confirm_companion,
    confirm_outline,
    add_textbook,
    attach_file,
    clear_current_chapter,
    continue_book,
    import_outline,
    list_chapters,
    list_textbooks,
    map_outline_chapter,
    merge_chapter,
    offset_needs_recheck,
    parse_file,
    set_current_chapter,
    set_page_offset,
    update_chapter,
    update_textbook,
)
from app.tutor.store import recent_sessions, waiting_for_an_adult
from app.validation import TITLE_MAX
from app.vision.store import (
    export_child_data,
    forget_child_media,
    media_count,
    media_deletion_preview,
    retention_of,
    set_retention,
    stored_media,
)
from app.web.auth import confirm_parent_password, issue_session, require_parent
from app.web.deps import MIGRATIONS, get_conn, template_globals

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter(prefix="/parent", dependencies=[Depends(require_parent)])

# Сколько страниц каталога осматривать при поиске файла книги. Каждая — это
# отдельный запрос с ожиданием до 15 секунд.
LOOK_AT_CANDIDATES = 3


def _back_to_pupil(
    child_id: int | None, subject_id: int | None = None
) -> RedirectResponse:
    """Настройка ученика правится на его же экране — туда и возврат.

    `subject_id` возвращает раскрытым тот предмет, в котором работали, и
    прокручивает к нему. Предметы на экране свёрнуты: при пяти предметах с
    книгой и главой каждый страница вырастала примерно до 7750 px, и правка
    текущей главы превращалась в длинный поиск. Без этого возврата каждая
    форма схлопывала всё обратно, и искать приходилось заново.
    """
    if child_id is None:
        return _back_to_parent_page()
    where = f"{get_settings().base_path}/parent/child/{child_id}"
    if subject_id is not None:
        where += f"?open={subject_id}#subject-{subject_id}"
    return RedirectResponse(where, status_code=303)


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
    """Семья целиком: кто есть и куда идти. Ничего учебного здесь больше нет.

    Предметы, учебники и главы уехали в раздел своего ученика. Общий список
    «все предметы всех детей» был бессмыслицей: у первоклассника и
    пятиклассника не пересекается ничего, а выбирать ребёнка в выпадающем
    списке при каждом добавлении главы — работа, которую интерфейс придумал
    сам себе.
    """
    children = []
    for child in list_children(conn):
        counts = conn.execute(
            "SELECT (SELECT COUNT(*) FROM subject WHERE child_id = c.id) AS subjects,"
            " (SELECT COUNT(*) FROM textbook b JOIN subject s ON s.id = b.subject_id"
            "  WHERE s.child_id = c.id) AS textbooks,"
            " (SELECT COUNT(*) FROM schedule_slot sl JOIN schedule_period p"
            "  ON p.id = sl.period_id WHERE p.child_id = c.id) AS lessons,"
            " (SELECT login FROM account WHERE child_id = c.id) AS login"
            " FROM child c WHERE c.id = ?",
            (child["id"],),
        ).fetchone()
        children.append({"row": child, "counts": counts})

    return templates.TemplateResponse(
        request,
        "parent_children.html",
        {
            "children": children,
            # «Позвать взрослого» доходит до взрослого здесь: раньше ребёнок
            # нажимал кнопку, видел «позови взрослого», а взрослый был на
            # работе и не узнавал об этом никогда.
            "stuck": waiting_for_an_adult(conn),
            "teachers": list(conn.execute("SELECT id, full_name, short_name FROM teacher ORDER BY full_name, id")),
            "parents": list(
                conn.execute(
                    "SELECT id, login, created_at FROM account WHERE role = 'parent'"
                    " ORDER BY id"
                )
            ),
            # Год подставляется из часов, а не зашит в шаблон: «2026» неверно с
            # января и двусмысленно в мае (2026/27 или 2025/26?).
            "school_year": school_year_of(now()),
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
    )


@router.get("/child/{child_id}")
def pupil_setup(
    request: Request,
    child_id: int,
    open: int | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Всё про одного ученика: предметы, их учебники, их главы, вход, вид экрана.

    Дерево, а не шесть плоских списков: учебник принадлежит предмету, глава —
    учебнику, и на экране это должно быть видно без выпадающих списков.
    """
    child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
    if child is None:
        raise NotFound("Такого ученика нет.")

    # Здесь — все годы: настройки это и есть место, где видно историю и где
    # прошлогодний предмет можно удалить. Год стоит в подписи каждой карточки,
    # а рабочие списки (задача, домашка, тест, расписание) показывают только
    # текущий — иначе после перехода везде стоят две «Математики».
    current_year = active_year(conn, child_id)
    subjects = []
    for subject in list_subjects(conn, child_id, all_years=True):
        # Учебники, тетради и сборники тестов — раздельно: это три разных
        # списка на экране, и решается разделение запросом, а не разметкой.
        described = {
            kind: [
                {
                    "row": book,
                    "chapters": list_chapters(conn, book["id"]),
                    # К какому учебнику подтверждён спутник и не устарело ли
                    # подтверждение: у учебника этой связи нет по смыслу.
                    "companion": companion_state(conn, book),
                    # Смещение печатной страницы подтверждали на ДРУГОМ файле?
                    # После замены PDF число титульных листов бывает другим, и
                    # прежнее число выдавать за проверенное нельзя.
                    "offset_stale": offset_needs_recheck(book),
                }
                for book in list_textbooks(conn, subject["id"], kind=kind)
            ]
            for kind in ("textbook", "workbook", "tests")
        }
        subjects.append(
            {
                "row": subject,
                "textbooks": described["textbook"],
                "workbooks": described["workbook"],
                "tests": described["tests"],
                # Учебник есть, а тетради или тестов нет — это и есть пробел,
                # который родителю надо показать. Предмет вовсе без книг
                # молчит: там не хватает не спутника, а учебника.
                "needs_workbook": bool(described["textbook"]) and not described["workbook"],
                "needs_tests": bool(described["textbook"]) and not described["tests"],
                "past": current_year is not None and subject["year"] < current_year,
                # Год будущего предмета подписывается так же явно, как
                # прошлогоднего. Заведённый заранее, он больше не переключает
                # действующую программу (см. `active_year`), и поэтому обязан
                # объяснять, почему его нет в рабочих списках.
                "future": current_year is not None and subject["year"] > current_year,
                # Сводка для свёрнутой карточки: ради чего сюда заходят чаще
                # всего — что проходим и всё ли на месте.
                "current_chapter": next(
                    (
                        book["row"]["id"] and chapter["title"]
                        for book in described["textbook"]
                        for chapter in book["chapters"]
                        if chapter["is_current"]
                    ),
                    None,
                ),
                "without_file": sum(
                    1
                    for kind in described.values()
                    for book in kind
                    if not book["row"]["file_path"]
                ),
            }
        )

    return templates.TemplateResponse(
        request,
        "parent_pupil.html",
        {
            "child": child,
            "subjects": subjects,
            # Куда можно продолжить книгу: любой другой предмет этого ученика.
            "other_subjects": [entry["row"] for entry in subjects],
            "teachers": list(
                conn.execute("SELECT id, full_name FROM teacher ORDER BY full_name")
            ),
            "login_row": conn.execute(
                "SELECT id, login FROM account WHERE child_id = ?", (child_id,)
            ).fetchone(),
            "periods": list_periods(conn, child_id),
            "school_year": school_year_of(now()),
            # Действующий год и все, между которыми его можно переключить.
            # Форма показывается только там, где выбирать есть из чего.
            "current_year": current_year,
            # Причина неудавшегося разбора называется словами, а не кодом.
            "parse_errors": PARSE_ERRORS,
            "years": subject_years(conn, child_id),
            # Какой предмет показать раскрытым: форма возвращается сюда с
            # `?open=N`, чтобы работа не схлопывалась после каждой правки.
            "open_subject": open,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            "active_tab": "study",
            **template_globals(),
        },
    )


def _subject_of(conn: sqlite3.Connection, *, book: int | None = None,
                chapter: int | None = None) -> int | None:
    """Предмет, к которому относится книга или глава.

    Нужен, чтобы после формы раскрылся тот же предмет: форма знает книгу, а
    экран сворачивает предметы. Тащить `subject_id` скрытым полем через два
    десятка форм значило бы двадцать мест, где его можно забыть.
    """
    if book is not None:
        row = conn.execute("SELECT subject_id FROM textbook WHERE id = ?", (book,)).fetchone()
        return int(row["subject_id"]) if row else None
    if chapter is not None:
        row = conn.execute(
            "SELECT b.subject_id FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
            " WHERE ch.id = ?",
            (chapter,),
        ).fetchone()
        return int(row["subject_id"]) if row else None
    return None


@router.post("/textbooks/{textbook_id}/pages")
def change_page_offset(
    textbook_id: int,
    child_id: int = Form(...),
    page_offset: int = Form(0),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Смещение между листом файла и печатной страницей книги."""
    set_page_offset(conn, textbook_id, page_offset)
    return _back_to_pupil(child_id, _subject_of(conn, book=textbook_id))


@router.post("/child/{child_id}/year")
def switch_active_year(
    child_id: int,
    year: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Переключить действующий учебный год ученика.

    Обычно год двигает переход через «Новый учебный год». Эта форма нужна там,
    где он не подходит: следующий год заведён заранее, или его выставила
    опечатка в правке предмета, которую уже поправили.
    """
    set_active_year(conn, child_id, year)
    return _back_to_pupil(child_id)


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
    teacher_name: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Учитель может прийти именем: заводить его отдельной формой ради одной
    строки — лишний шаг, а справочник всё равно нужен для замен в расписании."""
    fresh = add_subject(conn, child_id, name, year, teacher_id, teacher_name=teacher_name)
    return _back_to_pupil(child_id, fresh)


@router.post("/textbooks")
def create_textbook(
    subject_id: int = Form(...),
    title: str = Form(...),
    authors: str | None = Form(None),
    edition: str | None = Form(None),
    year: int | None = Form(None),
    kind: str = Form("textbook"),
    isbn: str | None = Form(None),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_textbook(conn, subject_id, title, authors, edition, year, kind=kind, isbn=isbn)
    return _back_to_pupil(child_id, subject_id)


@router.post("/chapters")
def create_chapter(
    textbook_id: int = Form(...),
    title: str = Form(...),
    number: str | None = Form(None),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_chapter(conn, textbook_id, title, number)
    return _back_to_pupil(child_id, _subject_of(conn, book=textbook_id))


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
    return _back_to_pupil(child_id)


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
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_subject(conn, subject_id, name, year, teacher_id)
    return _back_to_pupil(child_id, subject_id)


@router.post("/textbooks/edit")
def edit_textbook(
    textbook_id: int = Form(...),
    title: str = Form(...),
    authors: str | None = Form(None),
    edition: str | None = Form(None),
    year: int | None = Form(None),
    isbn: str | None = Form(None),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_textbook(conn, textbook_id, title, authors, edition, year, isbn)
    return _back_to_pupil(child_id, _subject_of(conn, book=textbook_id))


@router.post("/chapters/edit")
def edit_chapter(
    chapter_id: int = Form(...),
    title: str = Form(...),
    number: str | None = Form(None),
    child_id: int | None = Form(None),
    return_to_chapters: bool = Form(False),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_chapter(conn, chapter_id, title, number)
    if return_to_chapters:
        chapter = conn.execute("SELECT textbook_id FROM chapter WHERE id = ?", (chapter_id,)).fetchone()
        if chapter is None:
            raise NotFound("Такой главы нет.")
        return RedirectResponse(
            f"{get_settings().base_path}/parent/textbooks/{chapter['textbook_id']}/chapters#chapter-{chapter_id}",
            status_code=303,
        )
    return _back_to_pupil(child_id, _subject_of(conn, chapter=chapter_id))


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
    return _deletion_screen(request, kind, record_id, conn)


def _deletion_screen(request, kind, record_id, conn, *, error: str | None = None):
    with conn:
        conn.execute("BEGIN")
        described, title, losses, stamp = deletion_preview(conn, kind, record_id)
        last_parent = kind == "account" and last_parent_account(conn, record_id)
    return templates.TemplateResponse(
        request,
        "parent_delete.html",
        {
            "kind": kind,
            "record_id": record_id,
            "what": described.what,
            "title": title,
            "losses": losses,
            "last_parent": last_parent,
            "stamp": stamp,
            "error": error,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
        status_code=409 if error else 200,
    )


@router.post("/delete/{kind}/{record_id}")
def delete_entity(
    request: Request,
    kind: str,
    record_id: int,
    stamp: str = Form(""),
    current_password: str = Form(""),
    account: dict = Depends(require_parent),
    conn: sqlite3.Connection = Depends(get_conn),
):
    # Запрет на удаление последнего родительского входа держит сам store, в одной
    # транзакции с удалением; экран подтверждения только предупреждает заранее.
    if kind in {"child", "account"}:
        confirm_parent_password(request, account, current_password)
    try:
        delete_record(conn, kind, record_id, now(), stamp=stamp)
    except DeletionChanged as error:
        return _deletion_screen(request, kind, record_id, conn, error=str(error))
    if kind in {"period", "slot", "override", "mark"}:
        return _back_to_schedule()
    return _back_to_parent_page()


@router.post("/accounts")
def create_login(
    request: Request,
    login: str = Form(...),
    password: str = Form(...),
    role: str = Form("child"),
    child_id: int | None = Form(None),
    current_password: str = Form(""),
    account: dict = Depends(require_parent),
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
    if role == "parent":
        confirm_parent_password(request, account, current_password)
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
    request: Request,
    account_id: int = Form(...),
    password: str = Form(...),
    current_password: str = Form(""),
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
    confirm_parent_password(request, account, current_password)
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
    theme: str = Form("light"),
    density: str = Form("comfortable"),
    motivation_mode: str | None = Form(None),
    tts_enabled: bool = Form(False),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    set_child_view(
        conn,
        child_id,
        ui_profile=ui_profile,
        text_scale=text_scale,
        high_contrast=high_contrast,
        reduce_motion=reduce_motion,
        theme=theme,
        density=density,
        motivation_mode=motivation_mode,
        tts_enabled=tts_enabled,
    )
    return _back_to_pupil(child_id)


@router.post("/appearance")
def change_parent_appearance(
    theme: str = Form("light"), density: str = Form("comfortable"),
    account: dict = Depends(require_parent), conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    from app.profile.store import validate_appearance
    validate_appearance(theme, density)
    with conn:
        conn.execute("UPDATE account SET theme = ?, density = ? WHERE id = ?", (theme, density, account["id"]))
    return RedirectResponse(f"{get_settings().base_path}/", status_code=303)


def _book_for_outline(conn: sqlite3.Connection, textbook_id: int) -> sqlite3.Row:
    book = conn.execute(
        "SELECT b.*, s.child_id FROM textbook b JOIN subject s ON s.id = b.subject_id"
        " WHERE b.id = ?", (textbook_id,),
    ).fetchone()
    if book is None:
        raise NotFound("Такой книги нет.")
    return book


@router.get("/textbooks/{textbook_id}/outline-review")
def review_book_outline(
    request: Request, textbook_id: int, conn: sqlite3.Connection = Depends(get_conn),
):
    with conn:
        conn.execute("BEGIN")
        book = _book_for_outline(conn, textbook_id)
        if not book["outline_needs_review"]:
            return _back_to_pupil(book["child_id"], book["subject_id"])
        review = compare_outlines(conn, book)
    return templates.TemplateResponse(
        request, "parent_outline_review.html",
        {"book": book, "review": review, "authenticated": True, "is_parent": True,
         "active_page": "parent", **template_globals()},
    )


@router.post("/textbooks/{textbook_id}/outline-review/map")
def match_book_chapter(
    textbook_id: int, snapshot_id: int = Form(...), chapter_id: int = Form(...),
    stamp: str = Form(...), conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        book = _book_for_outline(conn, textbook_id)
        map_outline_chapter(conn, book, snapshot_id, chapter_id, stamp)
    return RedirectResponse(
        f"{get_settings().base_path}/parent/textbooks/{textbook_id}/outline-review",
        status_code=303,
    )


@router.post("/textbooks/{textbook_id}/confirm-outline")
def confirm_book_outline(
    textbook_id: int, stamp: str = Form(...), conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        book = _book_for_outline(conn, textbook_id)
        confirm_outline(conn, book, stamp)
    return _back_to_pupil(book["child_id"], book["subject_id"])


@router.get("/textbooks/{textbook_id}/chapters")
def maintain_chapters(
    request: Request, textbook_id: int, conn: sqlite3.Connection = Depends(get_conn),
):
    book = _book_for_outline(conn, textbook_id)
    return templates.TemplateResponse(
        request, "parent_book_chapters.html",
        {"book": book, "chapters": list_chapters(conn, textbook_id),
         "authenticated": True, "is_parent": True, "active_page": "parent", **template_globals()},
    )


@router.post("/textbooks/{textbook_id}/chapters/{chapter_id}/merge")
def merge_book_chapter(
    textbook_id: int, chapter_id: int, previous_id: int = Form(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    merge_chapter(conn, textbook_id, chapter_id, previous_id)
    return RedirectResponse(
        f"{get_settings().base_path}/parent/textbooks/{textbook_id}/chapters", status_code=303,
    )


@router.post("/textbooks/{textbook_id}/confirm-companion")
def reconfirm_companion(
    textbook_id: int, stamp: str = Form(...), conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    book = _book_for_outline(conn, textbook_id)
    if book["companion_of"] is None:
        raise NotFound("Для этой книги нет связанного учебника.")
    confirm_companion(conn, textbook_id, book["companion_of"], book["companion_source"], expected=stamp)
    return _back_to_pupil(book["child_id"], book["subject_id"])


@router.get("/school-year")
def school_year_screen(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Что произойдёт при переходе на новый учебный год — до нажатия.

    Операция необратимая (класс каждого ребёнка +1), поэтому у неё свой экран со
    списком, а не кнопка среди форм добавления.
    """
    return _render_school_year(request, conn)


def _render_school_year(
    request: Request, conn: sqlite3.Connection, error: str | None = None
):
    with conn:
        conn.execute("BEGIN")
        plan = school_year_plan(conn, school_year_of(now()))
    return templates.TemplateResponse(
        request,
        "parent_school_year.html",
        {
            "plan": plan,
            "error": error,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
        status_code=409 if error else 200,
    )


@router.post("/school-year")
def begin_school_year(
    request: Request,
    year: int | None = Form(None),
    stamp: str = Form(""),
    copy_subjects: bool = Form(False),
    conn: sqlite3.Connection = Depends(get_conn),
):
    if year is None or not stamp:
        return _render_school_year(request, conn, "Проверьте актуальный план и подтвердите переход.")
    try:
        start_school_year(conn, year, now(), copy_subjects=copy_subjects, stamp=stamp)
    except Conflict as exc:
        return _render_school_year(request, conn, str(exc))
    return _back_to_parent_page()


@router.get("/progress/{child_id}")
def progress_screen(
    request: Request, child_id: int, conn: sqlite3.Connection = Depends(get_conn)
):
    """Что спрашивали, где буксуют и сколько раз страж срабатывал.

    Что именно измеряется — важно называть точно. Экран показывает долю
    СРАБОТАВШИХ блокировок на сгенерированных подсказках, а не «долю утечек»:
    заблокированная подсказка — это предотвращённая утечка или ложное
    срабатывание, а пропущенный ответ система не видит вовсе и измерить не
    может. Знаменатель — только реплики модели: шаблонные ответы проверки
    («Верно!», «Пока не сходится») страж не проходят вовсе, и раньше они
    разбавляли знаменатель, занижая долю.
    """
    child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
    if child is None:
        raise NotFound("Такого ученика нет.")

    # «Отмечено самим» — это кнопка ребёнка «я решил сам», и только она.
    # Счёт «всё, что не `checked`» подписывал самоотчётом ребёнка и решение,
    # подтверждённое взрослым (`parent`), и разбор без источника вовсе.
    totals = conn.execute(
        "SELECT COUNT(*) AS sessions,"
        " SUM(outcome_source = 'checked') AS solved,"
        " SUM(outcome = 'solved' AND outcome_source = 'self_report') AS told,"
        " SUM(outcome = 'gave_up') AS stuck,"
        " SUM(confusions) AS confusions"
        " FROM session WHERE child_id = ?",
        (child_id,),
    ).fetchone()
    # `model IS NOT NULL` — это и есть «реплика пришла от модели»: у шаблонных
    # ответов и у сообщений об отказе транспорта модели нет.
    guard_stats = conn.execute(
        "SELECT SUM((m.model IS NOT NULL) + m.guard_retried) AS generated,"
        " SUM((m.guard_verdict = 'redacted') + m.guard_retried) AS redacted,"
        " SUM(m.guard_retried) AS retried,"
        " SUM(m.guard_verdict = 'error') AS errors"
        " FROM message m JOIN session s ON s.id = m.session_id"
        " WHERE s.child_id = ? AND m.role = 'helper'",
        (child_id,),
    ).fetchone()

    return templates.TemplateResponse(
        request,
        "parent_progress.html",
        {
            "child": child,
            "totals": totals,
            "guard": guard_stats,
            "sessions": recent_sessions(conn, child_id, limit=25),
            # По серии, а не по названию уровня: алфавит ставил «known» первым,
            # и блок «Где буксует» открывался выученными темами.
            "shaky": list(
                conn.execute(
                    "SELECT m.level, m.streak, m.due_date, m.day_total, t.name AS topic_name,"
                    " s.name AS subject_name"
                    " FROM mastery m JOIN topic t ON t.id = m.topic_id"
                    " JOIN subject s ON s.id = t.subject_id"
                    " WHERE m.child_id = ? ORDER BY m.streak, m.due_date, t.id LIMIT 20",
                    (child_id,),
                )
            ),
            "usage": conn.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(tokens_in + tokens_out), 0) AS tokens,"
                " COALESCE(SUM(cost_estimate), 0) AS cost FROM llm_usage"
            ).fetchone(),
            "usage_unknown": conn.execute("SELECT COUNT(*) FROM llm_unaccounted").fetchone()[0],
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            "active_tab": "progress",
            **template_globals(),
        },
    )


@router.get("/data/{child_id}")
def stored_data_screen(
    request: Request, child_id: int, conn: sqlite3.Connection = Depends(get_conn)
):
    """«Что хранится» — право родителя из docs/data-lifecycle.md, одним экраном."""
    child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
    if child is None:
        raise NotFound("Такого ученика нет.")

    counts = conn.execute(
        "SELECT (SELECT COUNT(*) FROM task WHERE child_id = c.id) AS tasks,"
        " (SELECT COUNT(*) FROM session WHERE child_id = c.id) AS sessions,"
        " (SELECT COUNT(*) FROM message m JOIN session s ON s.id = m.session_id"
        "  WHERE s.child_id = c.id) AS messages"
        " FROM child c WHERE c.id = ?",
        (child_id,),
    ).fetchone()

    return templates.TemplateResponse(
        request,
        "parent_data.html",
        {
            "child": child,
            "counts": counts,
            # Считается по вложениям: `task.image_path` после миграции 011 не
            # пишет никто, и «снимков» на экране было ноль всегда.
            "media_total": media_count(conn, child_id),
            "media": stored_media(conn, child_id)[:30],
            "retention": retention_of(conn),
            "backup_days": DEFAULT_KEEP_DAYS,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            "active_tab": "data",
            **template_globals(),
        },
    )


@router.get("/data/{child_id}/export")
def export_data(child_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    """Выгрузить всё одним файлом. Отдаётся как загрузка, а не как страница."""
    with conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM child WHERE id = ?", (child_id,)).fetchone():
            raise NotFound("Такого ученика нет.")
        data = export_child_data(conn, child_id)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    return Response(
        content=payload,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="teacher-child-{child_id}.json"'
        },
    )


@router.get("/data/{child_id}/forget-media")
def confirm_forget_media(
    request: Request, child_id: int, conn: sqlite3.Connection = Depends(get_conn)
):
    """«Что именно уйдёт» до нажатия, а не после.

    Массовое удаление оформлено тем же экраном подтверждения, что и удаление
    одной записи. Прежде кнопка сразу отправляла удаляющий POST, выглядела как
    соседняя спокойная выгрузка и не называла числа файлов — а снимки и PDF в
    копию базы не входят, и вернуть их обычным восстановлением нельзя.
    """
    return _forget_media_screen(request, child_id, conn)


def _forget_media_screen(request, child_id, conn, *, error: str | None = None):
    with conn:
        conn.execute("BEGIN")
        child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
        if child is None:
            raise NotFound("Такого ученика нет.")
        by_kind, stamp = media_deletion_preview(conn, child_id)
    return templates.TemplateResponse(
        request,
        "parent_forget_media.html",
        {
            "child": child,
            "by_kind": by_kind.items(),
            "total": sum(by_kind.values()),
            "stamp": stamp,
            "error": error,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
        status_code=409 if error else 200,
    )


@router.post("/data/{child_id}/forget-media")
def forget_media(
    request: Request, child_id: int, stamp: str = Form(""),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Удалить все снимки ребёнка сейчас — с дожатием WAL и VACUUM."""
    try:
        forget_child_media(conn, child_id, now(), stamp=stamp)
    except DeletionChanged as error:
        return _forget_media_screen(request, child_id, conn, error=str(error))
    return RedirectResponse(
        f"{get_settings().base_path}/parent/data/{child_id}", status_code=303
    )


@router.post("/data/retention")
def change_retention(
    media_days: int = Form(...),
    keep_originals: bool = Form(False),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    set_retention(conn, media_days=media_days, keep_originals=keep_originals, moment=now())
    if child_id is None:
        return _back_to_parent_page()
    return RedirectResponse(
        f"{get_settings().base_path}/parent/data/{child_id}", status_code=303
    )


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
    moment = now()
    day = local_date(moment)
    state = backup_state(settings.backup_dir, moment)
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
            "backup_unavailable": state is None,
            "backup_age_hours": backup_age,
            # Порог один и тот же для экрана и для /ready: иначе «Система»
            # показывала бы зелёное там, где монитор уже отдаёт 503.
            "backup_max_age_hours": BACKUP_MAX_AGE_HOURS,
            # Файлы, которые не удалось стереть вместе с записью. Показывать
            # безусловный успех удаления, когда файл остался на шаре, — значит
            # обещать родителю то, чего не произошло.
            "pending_erasures": pending_erasures(conn),
            "budget": budget_status(conn, day),
            "budget_reset_day": (day + timedelta(days=1)).isoformat(),
            # Состояние учебных функций по итогам настоящих операций. База,
            # схема и копии бывают в порядке при неработающем главном действии:
            # экран выглядел исправным, а подсказка не приходила.
            "features": states(conn),
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
    )


@router.post("/textbooks/{textbook_id}/file")
def upload_textbook_file(
    textbook_id: int,
    child_id: int | None = Form(None),
    file: UploadFile = File(...),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Приложить PDF учебника и сразу разобрать его на главы.

    Файл сначала стекает во временный на локальном диске, и лишь потом
    копируется на шару: writes по CIFS кусками по 64 КБ — это худшее, что
    можно сделать с сетевым хранилищем, а разбору всё равно нужен локальный
    файл целиком.

    Ручка синхронная (`def`, не `async def`): копирование на CIFS и разбор
    pypdf'ом файла до 200 МБ в цикле событий останавливали бы все запросы
    разом — вместе с `/ready`, который опрашивает монитор.

    Расширения мало: проверку исправности файла делает `attach_file` в
    staging, до подмены пути. Прежде повреждённый `bad.pdf` успевал стереть
    прежний файл и падал уже в разборщике — пятисоткой.
    """
    if not (file.filename or "").lower().endswith(".pdf"):
        raise Invalid("Нужен файл PDF.")

    settings = get_settings()
    identity = record_identity(conn, "textbook", textbook_id)
    staged = tempfile.NamedTemporaryFile(
        suffix=".pdf", dir=settings.db_path.parent, delete=False
    )
    staged_path = Path(staged.name)
    # Запись — внутри того же `try`: сбой на ней (диск полон, обрыв клиента)
    # оставлял файл рядом с базой, потому что до уборки исключение не доходило.
    try:
        with staged:
            while chunk := file.file.read(1 << 20):
                staged.write(chunk)
        moment = now()
        target = attach_file(
            conn, textbook_id, staged_path, settings.files_root, moment, expected_identity=identity,
        )
        parse_file(
            conn, textbook_id, moment, source=staged_path, expected_path=target,
            expected_identity=identity,
        )
    finally:
        staged_path.unlink(missing_ok=True)
    return _back_to_child(child_id)


@router.post("/books/{textbook_id}/find")
def find_book_file(
    request: Request,
    textbook_id: int,
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Найти файл книги в каталоге и приложить его, если издание подтверждено.

    Сам приложить сервис имеет право только тогда, когда точно знает, что это
    та книга: на странице кандидата стоит ТОТ ЖЕ ISBN. Одного совпадения
    названия мало — у одного учебника бывает несколько вёрсток с разной
    нумерацией задач, а «упражнение 12» в чужой вёрстке это другая задача.

    Не подтвердилось — родитель видит список кандидатов и выбирает сам; у тех,
    где файл уже нашёлся, кнопка прикладывает его одним нажатием. Так сходятся
    два обещания спецификации, которые до сих пор расходились: «скачивание
    только после выбора, чтобы не перепутать редакцию» и сознательно сделанное
    автоприкрепление.

    Осматриваются первые несколько кандидатов, а не только первый: у первого
    файла может не быть вовсе, и тогда прежний код молча показывал список,
    хотя книга лежала строкой ниже.

    Ребёнок сюда не попадает: роутер целиком закрыт `require_parent`, и это
    настройка, а не учебное действие.
    """
    book = conn.execute("SELECT * FROM textbook WHERE id = ?", (textbook_id,)).fetchone()
    if book is None:
        raise NotFound("Такой книги нет.")

    grade = conn.execute(
        "SELECT c.grade FROM child c JOIN subject s ON s.child_id = c.id WHERE s.id = ?",
        (book["subject_id"],),
    ).fetchone()
    try:
        candidates = find(
            book["title"],
            book["authors"],
            grade["grade"] if grade else None,
            book["kind"],
            book["isbn"],
        )
    except Exception:
        note(conn, "catalogue", ok=False, moment=now())
        raise
    note(conn, "catalogue", ok=True, moment=now())

    # Каждый осмотр — отдельный запрос к каталогу по 15 секунд; трёх довольно,
    # чтобы найти файл, и мало, чтобы родитель успел закрыть вкладку.
    seen = []
    for candidate in candidates[:LOOK_AT_CANDIDATES]:
        # Не открылась одна страница — остальные кандидаты не пропадают: выдача
        # уже получена, и родитель выберет из неё сам.
        try:
            look = look_at(candidate.url, book["isbn"])
        except Invalid:
            seen.append({"row": candidate, "files": [], "failed": True})
            continue
        if look.file_urls and look.isbn_matches:
            try:
                attach_from_url(
                    conn,
                    textbook_id,
                    look.file_urls[0],
                    get_settings().files_root,
                    now(),
                    page_url=candidate.url,
                )
            except Invalid:
                seen.append({"row": candidate, "files": list(look.file_urls), "attach_failed": True})
                continue
            return _back_to_pupil(child_id)
        seen.append({"row": candidate, "files": list(look.file_urls)})
    seen += [{"row": candidate, "uninspected": True} for candidate in candidates[LOOK_AT_CANDIDATES:]]
    why = None
    if candidates:
        if not book["isbn"]:
            why = "У книги не указан ISBN. Проверьте издание по странице каталога."
        elif any(item.get("attach_failed") for item in seen):
            why = "ISBN совпал, но файл не удалось приложить автоматически."
        else:
            why = ("На проверенных страницах ISBN не совпал — издание может быть"
                   " другим, с другой нумерацией задач.")

    return templates.TemplateResponse(
        request,
        "parent_book_find.html",
        {
            "book": book,
            "child_id": child_id,
            "candidates": seen,
            # Экран кандидатов служит и подбору тетради (`companion`); здесь
            # режим обычный, и лучше сказать это явно, чем полагаться на
            # `Undefined` в шаблоне.
            "new_book_for": None,
            # Почему не приложили сами — родителю это надо объяснить, иначе
            # список выглядит отказом поиска, а не просьбой подтвердить издание.
            "why": why,
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
    )


@router.post("/subjects/{subject_id}/companion")
def add_companion_from_catalogue(
    subject_id: int,
    page_url: str = Form(...),
    title: str = Form(...),
    url: str | None = Form(None),
    kind: str = Form("workbook"),
    child_id: int | None = Form(None),
    companion_of: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Завести книгу-спутник (тетрадь или сборник тестов) по выбору родителя.

    Название берётся из каталога: оно точнее введённого руками и содержит
    издание («Базовый уровень», «в 2-х частях»).

    Файлов на странице бывает несколько — тогда и записей несколько, по одной
    на файл, с суффиксом «Часть N»: у нас одна запись = один файл, и части
    учебников уже заведены так же. Если родитель выбрал конкретный файл
    кнопкой, заводится ровно он.
    """
    if kind not in COMPANION_WORDS:
        raise Invalid("Так подбирают только рабочую тетрадь или сборник тестов.")
    subject = conn.execute("SELECT * FROM subject WHERE id = ?", (subject_id,)).fetchone()
    if subject is None:
        raise NotFound("Такого предмета нет.")
    if not is_public_url(page_url):
        raise Invalid("Такую ссылку открыть нельзя — нужен обычный адрес в интернете.")

    files = [url] if url else list(look_at(page_url, None).file_urls)
    if not files:
        raise Invalid("На этой странице файла нет — приложите книгу сами.")

    # Суффикс не влезет в название длиной ровно в предел, поэтому режем заранее:
    # `clean_text` иначе отвечает 400 на верное действие родителя.
    stem = title.strip()[: TITLE_MAX - 12]
    parts = [
        (stem if len(files) == 1 else f"{stem}. Часть {number}", file_url)
        for number, file_url in enumerate(files, start=1)
    ]
    attach_companion_parts(
        conn, subject_id, parts, get_settings().files_root, now(),
        kind=kind, page_url=page_url, companion_of=companion_of,
    )
    return _back_to_pupil(child_id, subject_id)


@router.post("/books/{textbook_id}/companion")
def find_companion_for(
    request: Request,
    textbook_id: int,
    kind: str = Form("workbook"),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Подобрать к учебнику его спутника — рабочую тетрадь или сборник тестов.

    Список тетрадей берётся «на основании учебников» — так сказал владелец, —
    но САМ ЗАПРОС собирается из предмета и класса, а не из названия учебника:
    «Математика. 5 класс. Часть 1» каталог не находит вовсе, и на живых
    данных семьи так отвечали все десять книг. Название и автор учебника
    работают дальше, в ранжировании: в заголовке тетради пишут, к какому
    учебнику она.

    ISBN не передаётся: у спутника он свой, а чужой увёл бы поиск в заведомо
    пустую выдачу.

    Заводить запись сразу нельзя: ISBN на страницах каталога нет вовсе, и
    подтверждение родителя — единственная проверка издания, которая осталась.
    """
    if kind not in COMPANION_WORDS:
        raise Invalid("Так подбирают только рабочую тетрадь или сборник тестов.")
    book = conn.execute("SELECT * FROM textbook WHERE id = ?", (textbook_id,)).fetchone()
    if book is None:
        raise NotFound("Такой книги нет.")

    about = conn.execute(
        "SELECT c.grade, s.name AS subject FROM child c JOIN subject s ON s.child_id = c.id"
        " WHERE s.id = ?",
        (book["subject_id"],),
    ).fetchone()
    # Исход обращения к каталогу — то, из чего экран «Система» узнаёт, работает
    # ли поиск книг. Сервис обновляет статус при поиске учебника или спутника.
    try:
        candidates = find_companion(
            about["subject"] if about else book["title"],
            book["authors"],
            about["grade"] if about else None,
            kind,
        )
    except Exception:
        note(conn, "catalogue", ok=False, moment=now())
        raise
    note(conn, "catalogue", ok=True, moment=now())

    seen = []
    for candidate in candidates[:LOOK_AT_CANDIDATES]:
        try:
            look = look_at(candidate.url, None)
        except Invalid:
            seen.append({"row": candidate, "files": [], "failed": True})
            continue
        seen.append({"row": candidate, "files": list(look.file_urls)})
    seen += [{"row": candidate, "uninspected": True} for candidate in candidates[LOOK_AT_CANDIDATES:]]

    return templates.TemplateResponse(
        request,
        "parent_book_find.html",
        {
            "book": book,
            "child_id": child_id,
            "candidates": seen,
            "new_book_for": book["subject_id"],
            "new_book_kind": kind,
            "new_book_word": COMPANION_WORDS[kind],
            "why": f"Выберите {COMPANION_WORDS[kind]} к этому учебнику — издание"
            " подтверждаете вы: ISBN на страницах каталога нет.",
            "authenticated": True,
            "is_parent": True,
            "active_page": "parent",
            **template_globals(),
        },
    )


@router.post("/books/{textbook_id}/attach-url")
def attach_book_by_url(
    textbook_id: int,
    url: str = Form(...),
    page_url: str | None = Form(None),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Приложить книгу по ссылке, выбранной родителем из списка.

    `page_url` — страница каталога, откуда ссылка взята: кнопка скачивания
    отдаёт файл только той сессии, которая эту страницу открывала.
    """
    attach_from_url(
        conn, textbook_id, url, get_settings().files_root, now(), page_url=page_url
    )
    return _back_to_pupil(child_id)


@router.post("/textbooks/{textbook_id}/continue")
def continue_textbook(
    textbook_id: int,
    subject_id: int = Form(...),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Продолжить книгу в предмете следующего года — вместе с распознанным текстом.

    Исключение из правила «книги не копируются», и только по явной просьбе:
    издание на два класса («География. 5—6 классы») нужно и в следующем году, а
    заводить его заново значит ещё раз ждать распознавание всех страниц.
    """
    continue_book(conn, textbook_id, subject_id)
    return _back_to_pupil(child_id)


@router.post("/textbooks/{textbook_id}/outline")
def add_outline(
    textbook_id: int,
    outline: str = Form(...),
    child_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Оглавление списком: строка на главу, «12. Название» или просто название.

    Нужно потому, что PDF школьных учебников в открытом доступе нет, а
    оглавление есть всегда — хоть с задней обложки, хоть из интернета.
    """
    import_outline(conn, textbook_id, parse_outline(outline))
    return _back_to_child(child_id)


# Номер главы в начале строки: «12.», «§12.», «§ 12 —». Пробел после знака
# параграфа обязателен ровно настолько, насколько его поставил человек:
# разбор по первому пробелу уводил «§ 12. Название» в главу без номера, а
# «§12. Название» — в главу с номером, хотя на бумаге это одно и то же.
_OUTLINE_NUMBER = re.compile(r"^(?:§\s*)?(\d{1,3})(?:\s*[.)—-]\s*|\s+)(?=\S)")


def parse_outline(outline: str) -> list[tuple[str | None, str]]:
    """Оглавление из формы: строка на главу, «номер + название» или название."""
    parsed: list[tuple[str | None, str]] = []
    for line in outline.splitlines():
        line = line.strip(" .\t")
        if not line:
            continue
        found = _OUTLINE_NUMBER.match(line)
        if found is None:
            parsed.append((None, line))
        else:
            parsed.append((found[1], line[found.end():].strip()))
    return parsed


def _back_to_schedule() -> RedirectResponse:
    return RedirectResponse(get_settings().base_path + "/parent/schedule", status_code=303)


@router.get("/schedule")
def schedule_screen(
    request: Request,
    lesson: int | None = None,
    mark: int | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Сетка расписания и разовые изменения — по ребёнку и периоду.

    Отдельный экран, а не блок на «Что уже настроено»: там формы заводят
    справочники раз в год, а сюда родитель заходит с сентябрьским листком из
    школы и вбивает три десятка уроков подряд.
    """
    today = local_today()
    today_iso = today.isoformat()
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
        past_overrides = []
        upcoming_overrides = []
        for change in list_overrides(conn, child["id"], date.min, date.max):
            latest = max(change["date"], change["new_date"] or change["date"])
            (past_overrides if latest < today_iso else upcoming_overrides).append(change)
        children.append(
            {
                "row": child,
                "periods": periods,
                "subjects": list_subjects(conn, child["id"]),
                "marks": list_marks(conn, child["id"]),
                "overrides": upcoming_overrides,
                "past_overrides": past_overrides,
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
            "parity_names": PARITY_NAMES,
            "mark_names": MARK_KINDS,
            "edit_lesson_id": lesson,
            "edit_mark_id": mark,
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
    kind: str = Form("study"),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    add_period(conn, child_id, name, date_from, date_to, parity_anchor_date or None, kind)
    return _back_to_schedule()


@router.post("/schedule/periods/edit")
def edit_period(
    period_id: int = Form(...),
    name: str = Form(...),
    date_from: str = Form(...),
    date_to: str = Form(...),
    parity_anchor_date: str | None = Form(None),
    kind: str = Form("study"),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_period(conn, period_id, name, date_from, date_to, parity_anchor_date or None, kind)
    return _back_to_schedule()


@router.post("/schedule/periods/copy")
def clone_period(
    period_id: int = Form(...),
    name: str = Form(...),
    date_from: str = Form(...),
    date_to: str = Form(...),
    parity_anchor_date: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Следующая четверть на основе этой: сетка копируется, даты свои."""
    copy_period(conn, period_id, name, date_from, date_to, parity_anchor_date or None)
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
    note: str | None = Form(None),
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
        note=note,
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


@router.post("/schedule/mark")
def mark_one_lesson(
    child_id: int = Form(...),
    day: str = Form(...),
    kind: str = Form("note"),
    slot_id: int | None = Form(None),
    text: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Разовая метка: «контрольная», «принести альбом». Ничего не отменяет."""
    add_mark(conn, child_id, day, kind, slot_id=slot_id, text=text, moment=now())
    return _back_to_schedule()


@router.post("/schedule/mark/edit")
def edit_lesson_mark(
    mark_id: int = Form(...),
    day: str = Form(...),
    kind: str = Form(...),
    slot_id: int | None = Form(None),
    text: str | None = Form(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    update_mark(conn, mark_id, day, kind, slot_id=slot_id, text=text)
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
