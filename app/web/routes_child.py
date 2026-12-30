import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.clock import now, today as local_today
from app.config import get_settings
from app.errors import Invalid
from app.health import with_deadline
from app.profile.store import list_children, list_subjects, view_classes
from app.schedule.store import (
    MARK_KINDS,
    WEEKDAY_NAMES,
    Lesson,
    day_schedule,
    list_periods,
    marks_index,
    monday_of,
    period_on,
    week_schedule,
)
from app.tutor.homework import list_homework
from app.tutor.motivation import standing
from app.tutor.preparation import upcoming_tests
from app.tutor.store import due_topics, unread_parent_replies, waiting_for_an_adult
from app.textbooks.store import (
    get_current_chapter,
    list_chapters,
    list_textbooks,
    search_chapters,
)
from app.web.auth import current_account
from app.web.deps import get_conn, template_globals

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()


def _printed_page(pdf_page: int | None, page_offset: int) -> int | None:
    """Номер на странице книги по её листу в PDF."""
    if not pdf_page:
        return None
    printed = pdf_page - page_offset
    return printed if printed > 0 else None


templates.env.filters["printed_page"] = _printed_page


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
            "stuck": waiting_for_an_adult(conn),
            "authenticated": True,
            "is_parent": True,
            "active_page": "home",
            **template_globals(),
        },
    )


def _visible_child(
    conn: sqlite3.Connection, account: dict, child_id: int
) -> sqlite3.Row:
    """Карточка, которую этому вошедшему можно показать.

    404, а не 403: 403 подтвердил бы, что такой ребёнок существует. Проверка
    вынесена сюда, потому что теперь её делает не один экран, а каждый —
    забытая в новом роуте, она открыла бы чужой контур.
    """
    if account["role"] == "child" and account["child_id"] != child_id:
        raise HTTPException(status_code=404, detail="Такой карточки нет.")
    child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
    if child is None:
        raise HTTPException(status_code=404, detail="Такой карточки нет.")
    return child


def _child_book(conn: sqlite3.Connection, child_id: int, book_id: int) -> sqlite3.Row:
    """Книга этого ребёнка. Чужая — 404, как и чужая карточка."""
    book = conn.execute(
        "SELECT b.* FROM textbook b JOIN subject s ON s.id = b.subject_id"
        " WHERE b.id = ? AND s.child_id = ?",
        (book_id, child_id),
    ).fetchone()
    if book is None:
        raise HTTPException(status_code=404, detail="Такой книги нет.")
    return book


def _download_name(title: str) -> str:
    """Имя файла для сохранения — из названия книги, а не из пути на шаре."""
    safe = re.sub(r"[^\w .,()§-]+", " ", title, flags=re.UNICODE).strip()
    return f"{safe or 'книга'}.pdf"


BOOK_KINDS = (
    ("textbook", "Учебники"),
    ("workbook", "Тетради"),
    ("tests", "Сборники тестов"),
)


@router.get("/child/{child_id}/books")
def bookshelf_screen(
    request: Request,
    child_id: int,
    subject: str = "",
    kind: str = "",
    q: str = "",
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Полка: все книги ребёнка с фильтрами и поиском по названию.

    Карточка смешивала расписание, поиск правила и полные списки трёх видов
    книг по всем предметам — вместе с сообщением «Пока не добавлены» под
    каждым пустым. Ребёнку нужно другое: открыть нужную книгу и место, где он
    читал. Списки уезжают сюда, на карточке остаются книги ближайших уроков.

    `subject` — строка, а не `int | None`: вариант «Все» форма отправляет
    пустым значением, а FastAPI прощает ОТСУТСТВИЕ параметра, но не пустую
    строку на месте числа. Обычное нажатие «Показать» без выбранного предмета
    отвечало 422, и вместе с ним ломались поиск по названию и фильтр по виду.
    """
    child = _visible_child(conn, account, child_id)
    # Полка и её фильтр показывают один и тот же набор — предметы ТЕКУЩЕГО
    # учебного года. Прежнее условие сравнивало год предмета с ним же (всегда
    # истинно) и пропускало книги всех лет: прошлогодняя и заведённая заранее
    # стояли вперемешку с нынешними, а выбрать их предмет в фильтре было
    # нельзя. Все годы видны там, где им место, — в настройках ученика.
    subjects = list_subjects(conn, child_id)
    known = [row["id"] for row in subjects]
    wanted = int(subject) if subject.isdigit() and int(subject) in known else None
    books: list = []
    if known:
        marks = ", ".join("?" * len(known))
        query = (
            "SELECT b.*, s.name AS subject_name,"
            " (SELECT title FROM chapter WHERE id = b.last_chapter_id) AS last_chapter_title"
            " FROM textbook b JOIN subject s ON s.id = b.subject_id"
            f" WHERE b.subject_id IN ({marks})"
        )
        params: list = list(known)
        if wanted is not None:
            query += " AND b.subject_id = ?"
            params.append(wanted)
        if kind in dict(BOOK_KINDS):
            query += " AND b.kind = ?"
            params.append(kind)
        books = list(conn.execute(query + " ORDER BY s.name, b.kind, b.title", params))
        # Поиск — в Python, а не `LIKE`: SQLite не знает регистра кириллицы, и
        # «математика» не находила «Математика 5 класс», а `%` и `_` из строки
        # поиска работали подстановкой. Книг у ребёнка десятки.
        needle = q.strip().casefold()
        if needle:
            books = [
                book
                for book in books
                if needle in (book["title"] or "").casefold()
                or needle in (book["authors"] or "").casefold()
            ]

    return templates.TemplateResponse(
        request,
        "child_books.html",
        {
            "child": child,
            "books": books,
            "subjects": subjects,
            "kinds": BOOK_KINDS,
            "chosen_subject": wanted,
            "chosen_kind": kind if kind in dict(BOOK_KINDS) else "",
            "query": q,
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "books",
            **template_globals(),
        },
    )


@router.get("/child/{child_id}/book/{book_id}")
def book_screen(
    request: Request,
    child_id: int,
    book_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Обложка книги: чем она является, что в ней есть и как её открыть."""
    child = _visible_child(conn, account, child_id)
    book = _child_book(conn, child_id, book_id)
    return templates.TemplateResponse(
        request,
        "child_book.html",
        {
            "child": child,
            "book": book,
            # Место, где ребёнок читал в прошлый раз, — «Продолжить чтение».
            "last_chapter": conn.execute(
                "SELECT id, title FROM chapter WHERE id = ?", (book["last_chapter_id"],)
            ).fetchone() if book["last_chapter_id"] else None,
            "chapters": list_chapters(conn, book_id),
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "child",
            **template_globals(),
        },
    )


@router.get("/child/{child_id}/book/{book_id}/file")
def book_file(
    child_id: int,
    book_id: int,
    download: int = 0,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> FileResponse:
    """Сам PDF. Листает встроенный просмотрщик браузера.

    Своей листалки нет намеренно: Range-запросы Starlette отдаёт сам, а
    просмотрщик умеет страницы, поиск по тексту, масштаб и печать — на хосте
    со свободным гигабайтом памяти постраничный рендер книги не поместился бы.

    `stat` делается здесь, а не внутри `FileResponse`, по двум причинам: файла
    может не быть (шару пересобрали, файл удалили руками) — это 404, а не
    пятисотка; и файл лежит на CIFS, которая умеет висеть бесконечно, поэтому
    обращение к ней идёт через `with_deadline`. Тело отдаётся потоком уже без
    ограничения ожидания — обернуть чтение внутри `FileResponse` нечем: при
    мёртвой шаре подвиснет этот запрос, остальные экраны останутся живыми.
    """
    _visible_child(conn, account, child_id)
    book = _child_book(conn, child_id, book_id)
    if not book["file_path"]:
        raise HTTPException(status_code=404, detail="К этой книге не приложен файл.")

    path = Path(book["file_path"])
    stat = with_deadline("book-file", path.stat, None)
    if stat is None or not stat.st_size:
        raise HTTPException(status_code=404, detail="Файл книги сейчас недоступен.")

    return FileResponse(
        path,
        stat_result=stat,
        media_type="application/pdf",
        filename=_download_name(book["title"]),
        content_disposition_type="attachment" if download else "inline",
    )


@router.get("/child/{child_id}/chapter/{chapter_id}")
def chapter_screen(
    request: Request,
    child_id: int,
    chapter_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Глава целиком: текст правила, книга и страница.

    Поиск находил нужную главу, но открыть её было негде: результат был
    неинтерактивным `<div>` с коротким отрывком, и ребёнку приходилось
    запоминать название и искать книгу заново. У книги без PDF распознанный
    текст главы вообще нельзя было прочитать целиком.
    """
    child = _visible_child(conn, account, child_id)
    chapter = conn.execute(
        "SELECT ch.*, b.title AS book_title, b.id AS book_id, b.file_path,"
        # `page_from` — ЛИСТ файла, а ребёнок называет номер, напечатанный в
        # углу страницы. Разницу хранит `page_offset`, и без неё переход
        # «разобрать отсюда» подставлял в пометку лист, а `page_text_for`
        # прибавлял смещение второй раз — в контекст уезжала не та страница.
        " b.page_offset AS page_offset,"
        " s.name AS subject_name"
        " FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
        " JOIN subject s ON s.id = b.subject_id"
        " WHERE ch.id = ? AND s.child_id = ? AND ch.outline_retired = 0",
        (chapter_id, child_id),
    ).fetchone()
    if chapter is None:
        # Чужая глава — 404, как и чужая карточка: 403 подтвердил бы, что она есть.
        raise HTTPException(status_code=404, detail="Такой главы нет.")

    # Запоминается ЯВНО открытая глава — по ней книга предлагает «Продолжить
    # чтение». Не «текущая глава» родителя: та про то, что проходят в школе, а
    # это про то, где остановился читающий. Читающий — ребёнок: родитель видит
    # его экраны, и его просмотр главы переписывал ребёнку место чтения.
    if account["role"] == "child":
        conn.execute(
            "UPDATE textbook SET last_chapter_id = ? WHERE id = ?",
            (chapter_id, chapter["book_id"]),
        )
        conn.commit()

    return templates.TemplateResponse(
        request,
        "child_chapter.html",
        {
            "child": child,
            "chapter": chapter,
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "child",
            **template_globals(),
        },
    )


@router.get("/child/{child_id}/search")
def search_screen(
    request: Request,
    child_id: int,
    q: str = "",
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """«Где это объясняется» — полнотекстовый поиск по своим учебникам.

    Ищет только по книгам этого ребёнка: чужие учебники не его дело, а
    пятикласснику незачем видеть букварь младшего.
    """
    child = _visible_child(conn, account, child_id)
    return templates.TemplateResponse(
        request,
        "child_search.html",
        {
            "child": child,
            "query": q,
            "found": search_chapters(conn, child_id, q) if q.strip() else [],
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "child",
            **template_globals(),
        },
    )


@router.get("/child/{child_id}/schedule")
def child_schedule(
    request: Request,
    child_id: int,
    week: str | None = None,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Неделя целиком, сегодняшний день выделен.

    `week` — любой день нужной недели, чтобы листать соседние: номер недели в
    адресе означал бы ISO-нумерацию, а школьная неделя считается от якоря
    периода и с ней не совпадает.
    """
    child = _visible_child(conn, account, child_id)
    today = local_today()
    if week:
        try:
            anchor = date.fromisoformat(week)
        except ValueError:
            raise Invalid("Неделя указывается датой вида 2026-09-07.") from None
    else:
        anchor = today

    monday = monday_of(anchor)
    week = week_schedule(conn, child_id, monday)
    # Отрезок запроса меток считается по ФАКТИЧЕСКИМ занятиям недели, а не по
    # её календарным границам. Метка висит на паре «исходная дата + урок», и у
    # перенесённого урока эта дата лежит за пределами показываемой недели:
    # урок, перенесённый с 7 на 15 сентября, виден на неделе 14-го, а «принести
    # альбом» осталось на 7-м — метка не находилась и на экране её не было.
    edges = [monday.isoformat(), (monday + timedelta(days=6)).isoformat()]
    edges += [
        lesson.origin_date for _, lessons in week for lesson in lessons if lesson.origin_date
    ]
    marks = marks_index(conn, child_id, min(edges), max(edges))
    periods = list_periods(conn, child_id)
    days = [
        {
            "date": day,
            "name": WEEKDAY_NAMES[day.isoweekday() - 1],
            "lessons": lessons,
            "is_today": day == today,
            "period": next(
                (period for period in periods if period["date_from"] <= day.isoformat() <= period["date_to"]),
                None,
            ),
            # Метки на весь день («принести форму», «медосмотр») — в шапке дня,
            # а не на каждом уроке: они не про урок.
            "marks": marks.get((day.isoformat(), None), []),
        }
        for day, lessons in week
    ]
    return templates.TemplateResponse(
        request,
        "child_schedule.html",
        {
            "child": child,
            "days": days,
            # Метка ищется по дню, к которому урок привязан в сетке: у
            # перенесённого это исходная дата, иначе контрольная пропадала с
            # экрана ровно в тот день, когда её пишут.
            "marks_on": lambda lesson, day: _lesson_marks(marks, lesson, day),
            "mark_title": MARK_KINDS.get,
            "monday": monday,
            "previous_week": (monday - timedelta(days=7)).isoformat(),
            "next_week": (monday + timedelta(days=7)).isoformat(),
            "this_week": monday == monday_of(today),
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "child",
            **template_globals(),
        },
    )


def _lesson_marks(
    marks: dict[tuple[str, int | None], list[sqlite3.Row]], lesson: Lesson, day: date
) -> list[sqlite3.Row]:
    if lesson.slot_id is None or lesson.status == "moved-out":
        return []
    return marks.get((lesson.origin_date or day.isoformat(), lesson.slot_id), [])


# Дальше недели вперёд не смотрим: если за семь дней ни одного урока, дело не в
# выходных, а в каникулах или незаполненном расписании — так и надо сказать.
LOOK_AHEAD_DAYS = 7


def _next_school_day(conn: sqlite3.Connection, child_id: int, today: date) -> dict:
    """Ближайший учебный день вперёд — не календарное завтра.

    В пятницу вечером и в субботу карточка отвечала про субботу и воскресенье
    («уроков нет»), а вопрос ребёнка — про понедельник: что собирать в рюкзак.
    """
    for shift in range(1, LOOK_AHEAD_DAYS + 1):
        day = today + timedelta(days=shift)
        lessons = day_schedule(conn, child_id, day, with_cancelled=False)
        if lessons:
            return {
                "next_lessons": lessons,
                "next_name": WEEKDAY_NAMES[day.isoweekday() - 1],
                "next_date": day,
                "next_is_tomorrow": shift == 1,
            }
    return {
        "next_lessons": [],
        "next_name": None,
        "next_date": None,
        "next_is_tomorrow": False,
    }


def _plan_for_today(
    conn: sqlite3.Connection, child_id: int, today: date, ahead: dict
) -> dict:
    """Что сделать сегодня — из того, что сервис уже знает.

    Сроки домашки, ближайший учебный день, метки «принести» и темы к повторению
    лежали по разным экранам, и собрать из них вечер приходилось человеку.
    План детерминированный: ничего не придумывается, всё выводится из записей, —
    поэтому он не спорит с самими экранами и не заводит новых обязательств.

    Ручной перестановки пунктов здесь нет намеренно: пунктов три-пять, они
    упорядочены по сроку, а состояние «отложено» на каждый пункт — это больше
    механики, чем стоит экран.
    """
    horizon = ahead["next_date"] or today
    steps = []
    for task in list_homework(conn, child_id, only_open=True):
        if task["due_date"] > horizon.isoformat():
            continue
        steps.append(
            {
                "what": f"{task['subject_name']}: {task['text']}",
                "when": task["due_date"],
                # Просроченное не исчезает и не прячется: невыполненное вчера —
                # не «мимо», а первое, что надо сделать.
                "late": task["due_date"] < today.isoformat(),
                "link": f"/child/{child_id}/homework",
            }
        )

    # Вещи, которые нужно взять, — отдельным списком: это не задание, а сборы.
    # Собираются они по ФАКТИЧЕСКИМ занятиям сегодняшнего и ближайшего учебного
    # дня, а не сырым запросом меток за отрезок дат. Прежний запрос брал всё
    # подряд: метка отменённого урока всё равно попадала в сборы, метка
    # перенесённого искалась не в том дне, а контрольная стояла в строке
    # «Взять с собой» — к ней готовятся, а не кладут её в рюкзак.
    bring: list = []
    tests: list = []
    for day in [when for when in (today, ahead["next_date"]) if when is not None]:
        lessons = day_schedule(conn, child_id, day, with_cancelled=False)
        span = [day.isoformat()] + [
            lesson.origin_date for lesson in lessons if lesson.origin_date
        ]
        marks = marks_index(conn, child_id, min(span), max(span))
        rows = list(marks.get((day.isoformat(), None), []))
        for lesson in lessons:
            rows.extend(_lesson_marks(marks, lesson, day))
        bring += [row for row in rows if row["kind"] == "bring"]
        tests += [row for row in rows if row["kind"] == "test"]
    return {"steps": steps, "bring": bring, "tests": tests}


@router.get("/child/{child_id}")
def child_card(
    request: Request,
    child_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    child = _visible_child(conn, account, child_id)
    today = local_today()
    subjects = list_subjects(conn, child_id)
    # Отсутствие периода доказывает только отсутствие данных. Прежде оно прямо
    # называлось каникулами, и при первичной настройке или забытом новом
    # полугодии ребёнок читал «Каникулы» в обычный учебный день.
    today_period = period_on(conn, child_id, today)
    ahead = _next_school_day(conn, child_id, today)
    # Три списка, а не один с фильтром в шаблоне: раздельный учёт — это то, что
    # видит родитель, и решаться он должен запросом, а не разметкой.
    textbooks = {row["id"]: list_textbooks(conn, row["id"], kind="textbook") for row in subjects}
    workbooks = {row["id"]: list_textbooks(conn, row["id"], kind="workbook") for row in subjects}
    tests = {row["id"]: list_textbooks(conn, row["id"], kind="tests") for row in subjects}
    all_books = [
        book for books in (*textbooks.values(), *workbooks.values(), *tests.values())
        for book in books
    ]
    current = {book["id"]: get_current_chapter(conn, book["id"]) for book in all_books}
    # Главы нужны только родителю — для выбора текущей прямо здесь. Тетрадь в
    # этом списке наравне с учебником: место, где ребёнок сейчас упражняется,
    # отмечают и в ней. Ребёнку их список не показывается и не запрашивается.
    chapters = (
        {book["id"]: list_chapters(conn, book["id"]) for book in all_books}
        if account["role"] == "parent"
        else {}
    )
    return templates.TemplateResponse(
        request,
        "child_card.html",
        {
            "child": child,
            "subjects": subjects,
            # «Что сегодня и что дальше» — то, ради чего карточку открывают
            # утром и вечером. Отменённое здесь не показывается: это ответ на
            # вопрос «что брать с собой», а не летопись изменений.
            "today_lessons": day_schedule(conn, child_id, today, with_cancelled=False),
            "today_holiday": today_period is not None and today_period["kind"] == "holiday",
            "today_unplanned": today_period is None,
            "holiday_name": today_period["name"] if today_period is not None else None,
            **ahead,
            # Один список вместо четырёх экранов: срочное задание, вещи на
            # ближайший учебный день и тема к повторению.
            "plan": _plan_for_today(conn, child_id, today, ahead),
            "mark_title": MARK_KINDS.get,
            # Ответ взрослого в разборе, который ребёнок ещё не открывал.
            # Без этой метки ответ, написанный после того как вкладка закрыта,
            # обнаруживался только случайным открытием истории.
            "answered": unread_parent_replies(conn, child_id),
            # Пятиминутное повторение: темы, которые пора освежить. Пусто —
            # блока нет вовсе: обещать «здесь появятся темы» на экране ребёнка
            # незачем, это забота родителя.
            "due": due_topics(conn, child_id, today),
            "standing": standing(conn, child_id, today),
            # Вход ученика — часть карточки, а не отдельная запись в настройках:
            # логин и пароль правит родитель там, где видно, чей это вход.
            # Ребёнку он не показывается: свой логин он и так знает, а форма
            # смены пароля у него в руках — это отзыв доступа у родителя.
            "login_row": (
                conn.execute(
                    "SELECT id, login FROM account WHERE child_id = ?", (child_id,)
                ).fetchone()
                if account["role"] == "parent"
                else None
            ),
            "textbooks": textbooks,
            "upcoming_tests": upcoming_tests(conn, child_id, today),
            "workbooks": workbooks,
            "tests": tests,
            "current": current,
            "chapters": chapters,
            # Карточку открывают и ребёнок, и родитель, а вид задан ребёнком:
            # родитель должен видеть ровно тот экран, который настроил.
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "child",
            # Полоса разделов ученика: это её вкладка «Обзор». У остальных
            # детских экранов своей вкладки в полосе нет, и подсвечивать там
            # нечего — родитель на странице, которой в полосе не значится.
            "active_tab": "overview",
            **template_globals(),
        },
    )
