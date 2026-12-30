"""Разбор задачи — то, ради чего сервис затевался.

Ребёнок приносит задачу, помощник ведёт его лестницей подсказок и ни на одной
ступени не называет ответ. Каждое действие — обычная форма с 303 на тот же
разбор; JavaScript добавляет режим занятия и черновик. Подсказка возвращается
целиком, без потока ответа по мере генерации (SSE).
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from time import monotonic

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.clock import now, today as local_today
from app.config import get_settings
from app.db import checkpoint_deleted_data
from app.deletion import _remember_to_erase, erase_pending
from app.errors import Conflict, Invalid
from app.features import note
from app.profile.store import list_subjects, view_classes
from app.tutor import dialog
from app.tutor import preparation as prep
from app.tutor.homework import (
    add_homework,
    answer_quiz_item,
    count_quizzes,
    current_chapters_by_subject,
    list_homework,
    list_quizzes,
    make_quiz,
    quiz_items,
    quiz_score,
    set_homework_status,
    skip_uncheckable_item,
    task_for_homework,
    task_for_quiz_item,
    update_homework,
)
from app.textbooks.store import list_textbooks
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
    publish_original,
    store_upload,
    transcribe,
)
from app.tutor.store import (
    NOTE_TO_HELPER_MAX,
    PRACTICE_ATTEMPTS_MAX,
    PRACTICE_TARGET,
    TASK_TEXT_MAX,
    add_task,
    agreeing_subject,
    answer_practice,
    can_check,
    chapter_for_context,
    check_answer,
    claim_new_session,
    confirm_by_parent,
    confirm_draft,
    count_drafts,
    count_sessions,
    drafts_of,
    finish,
    hint,
    history,
    make_practice,
    mark_parent_reply_seen,
    own_chapter,
    override_reference,
    reference_retry_ready,
    recent_sessions,
    release_new_session,
    reopen_with_parent,
    session_of,
    solve,
    start_session,
    task_for_practice_item,
    topic_of,
)
from app.validation import clean_multiline_text, clip_text
from app.web.auth import current_account, require_parent
from app.web.deps import get_conn, template_globals

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()

# Сколько файлов принимается одной формой. Это одна задача, а не весь учебник:
# без предела каждое вложение — это ещё до полутора минут распознавания подряд,
# и ответ формы обрывался раньше, чем заканчивалась серверная работа.
MAX_ATTACHMENTS = 5
# И сколько всего байт. Отдельные пределы на файл (20 МБ снимок, 25 МБ запись)
# не ограничивали пакет: пять записей по 25 МБ — это 125 МБ на диске ВМ, где
# свободно около гигабайта, и до шести минут ожидания Whisper подряд.
MAX_ATTACHMENTS_BYTES = 40 * 1024 * 1024
# И сколько всего секунд. Ни числом файлов, ни их весом время не ограничено:
# пять записей голоса — это до пяти ожиданий Whisper по 180 секунд подряд, то
# есть до 900, а Apache обрывает соединение по `timeout = 300`. Ребёнок в этом
# случае не видит ни ошибки, ни задачи, хотя модель отработала и токены
# потрачены. 240 секунд, а не 300: запросу ещё нужен запас на подсказку и на
# ответ.
#
# Предел стоит на ПАКЕТЕ, и проверкой «осталось ли время» он не держится:
# два распознавания по 179 секунд каждое проходят проверку и дают 358 — вдвое
# больше, чем отпущено. Поэтому остаток бюджета ОГРАНИЧИВАЕТ само ожидание
# каждого файла: Whisper и модель получают тайм-аут не больше остатка, и
# последний файл посчитан наравне с остальными.
#
# Чего предел не делает: уже распознанные части при отказе не сохраняются.
# Задача заводится одной транзакцией в конце, и её половины не бывает —
# ребёнок отправляет файлы ещё раз, а работа модели над прочитанными
# повторяется. Это цена простоты, и называть её «ничего не теряется» неверно.
MAX_ATTACHMENTS_SECONDS = 240
DICTATION_MAX_BYTES = 8 * 1024 * 1024
DICTATION_SECONDS = 60


def _child_or_404(conn: sqlite3.Connection, account: dict, child_id: int) -> sqlite3.Row:
    if account["role"] == "child" and account["child_id"] != child_id:
        raise HTTPException(status_code=404, detail="Такой карточки нет.")
    child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
    if child is None:
        raise HTTPException(status_code=404, detail="Такой карточки нет.")
    return child


def _back_to_session(
    session_id: int, *, practice_item: int | None = None, practice_status: str | None = None,
) -> RedirectResponse:
    """Назад в разбор. К свежей реплике возвращает не адрес, а фокус.

    Блок ответа стоит сразу под последним сообщением, и `autofocus` на его поле
    заставляет браузер показать оба: и реплику, и поле, в которое писать
    дальше. Якоря в `Location` тут были бы хуже — фрагмент уезжает в историю
    браузера и в любой разбор этого адреса.
    """
    location = f"{get_settings().base_path}/session/{session_id}"
    if practice_item is not None:
        location += f"?practice_item={practice_item}#practice-{practice_item}"
    elif practice_status is not None:
        location += f"?practice_status={practice_status}#practice-title"
    return RedirectResponse(location, status_code=303)


@router.get("/child/{child_id}/ask")
def ask_screen(
    request: Request,
    child_id: int,
    book_id: int | None = None,
    place: str = "",
    chapter_id: int | None = None,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Форма задачи. `book_id`, `place` и `chapter_id` приходят из книги.

    Переход «читаю → не понимаю → спрашиваю» переносит контекст: искать тот же
    учебник заново в общем списке ребёнку не надо. Подставленное значение
    проверяется как любое другое — чужая книга даёт 404, а не подставляется.

    Глава переносится отдельным полем, а не выводится из книги: вопрос бывает
    из главы, которую в школе уже прошли, и тогда отмеченная «текущая» — не та
    тема. Проверяется она здесь же, чтобы форма не показывала поле, которое
    сервер потом отвергнет.
    """
    child = _child_or_404(conn, account, child_id)
    chosen_subject, chosen_book = agreeing_subject(conn, child_id, None, book_id)
    chosen_chapter = own_chapter(conn, chosen_subject, chapter_id)
    if chosen_chapter is not None and chosen_book is not None and chosen_chapter["textbook_id"] != chosen_book["id"]:
        raise Invalid("Эта глава относится к другой книге.")
    subjects = list_subjects(conn, child_id)
    if chosen_subject is not None and all(subject["id"] != chosen_subject for subject in subjects):
        subjects.extend(
            subject for subject in list_subjects(conn, child_id, all_years=True)
            if subject["id"] == chosen_subject
        )
    # Книги всех предметов одним списком: ребёнок выбирает ту, из которой
    # задание, и вид («тетрадь») стоит в подписи, а не отдельным выбором.
    books = [
        {**dict(book), "school_year": subject["year"]}
        for subject in subjects for book in list_textbooks(conn, subject["id"])
    ]
    return templates.TemplateResponse(
        request,
        "tutor_ask.html",
        {
            "child": child,
            "subjects": subjects,
            "books": books,
            "chosen_book": chosen_book["id"] if chosen_book is not None else None,
            "chosen_subject": chosen_subject,
            "chosen_chapter": chapter_id,
            "chosen_chapter_title": chosen_chapter["title"] if chosen_chapter is not None else None,
            "chosen_place": place[:60],
            "sessions": recent_sessions(conn, child_id, limit=8),
            # Распознанные, но не подтверждённые условия. Без этого блока
            # закрытая после OCR вкладка теряла работу модели: обычная история
            # показывает только разборы, а разбора у черновика нет.
            "drafts": drafts_of(conn, child_id),
            # Пределы пакета — на страницу: скрипт предупреждает о переборе до
            # отправки теми же числами, которыми отказывает сервер.
            "max_attachments": MAX_ATTACHMENTS,
            "max_attachment_bytes": MAX_ATTACHMENTS_BYTES,
            # Что экран обещает про оригиналы, зависит от настройки семьи.
            # Безусловное «удаляются сразу» было неправдой при включённом
            # сохранении: обещание и поведение расходились молча.
            "keep_originals": retention_of(conn).keep_originals,
            "media_days": retention_of(conn).media_days,
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "ask",
            **template_globals(),
        },
    )


# Сколько разборов на странице истории. Экран «последние восемь» остаётся
# коротким — здесь листают.
HISTORY_PAGE = 20


@router.get("/child/{child_id}/history")
def history_screen(
    request: Request,
    child_id: int,
    offset: int = 0,
    drafts: int = 0,
    quizzes: int = 0,
    only: str = "",
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Вся история: разборы, черновики и тесты — с листанием и фильтром.

    Короткие списки на рабочих экранах остаются короткими, но обрывались они
    насовсем: старый незаконченный разбор, черновик или тест выпадал из
    навигации, как только появлялись новые, и открыть его можно было только
    угадав номер в адресе. Родителю здесь же доступно точечное удаление
    разбора — оно уже было, но дотянуться до старой записи было нечем.

    Листание у каждого списка своё. Общий `offset` не работал: кнопки зависели
    только от числа разборов, и при двадцати одном черновике без единого
    разбора кнопки не появлялось вовсе — двадцать первый черновик оставался
    недостижим.

    Сдвиг приводится к длине списка: после удаления записей ссылка «Показать
    ещё» вела за конец, и экран печатал «Показаны 21–20 из 20» над пустым списком.
    """
    child = _child_or_404(conn, account, child_id)
    only_open = only == "open"
    total = count_sessions(conn, child_id, only_open=only_open)
    drafts_total = count_drafts(conn, child_id)
    quizzes_total = count_quizzes(conn, child_id)

    def within(at: int, count: int) -> int:
        last_page = max(count - 1, 0) // HISTORY_PAGE * HISTORY_PAGE
        return min(max(at, 0), last_page)

    offset = within(offset, total)
    drafts_offset = within(drafts, drafts_total)
    quizzes_offset = within(quizzes, quizzes_total)
    return templates.TemplateResponse(
        request,
        "tutor_history.html",
        {
            "child": child,
            "sessions": recent_sessions(
                conn, child_id, limit=HISTORY_PAGE, offset=offset, only_open=only_open
            ),
            "drafts": drafts_of(
                conn, child_id, limit=HISTORY_PAGE, offset=drafts_offset
            ),
            "drafts_total": drafts_total,
            "drafts_offset": drafts_offset,
            "quizzes": list_quizzes(
                conn, child_id, limit=HISTORY_PAGE, offset=quizzes_offset
            ),
            "quizzes_total": quizzes_total,
            "quizzes_offset": quizzes_offset,
            "total": total,
            "offset": offset,
            "page": HISTORY_PAGE,
            "only_open": only_open,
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
    book_id: int | None = Form(None),
    chapter_id: int | None = Form(None),
    place: str | None = Form(None),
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
    _not_for_the_parent(account)
    # Предмет и книга проверяются ПЕРВЫМИ — до чтения файлов и до единого
    # вызова модели. Подставленный в форму `subject_id` второго ребёнка
    # проходил насквозь: внешний ключ подтверждает существование записи, а не
    # то, что она этого ребёнка, и текст чужой текущей главы уезжал в контекст.
    # Здесь же они сводятся в один контекст: книга чужого предмета — отказ, а
    # книга без предмета сама его и задаёт.
    subject_id, book = agreeing_subject(conn, child_id, subject_id, book_id)
    # Глава из перехода проверяется здесь же и по той же причине: чужая глава —
    # это её текст в контексте модели, и узнать об этом надо до чтения файлов.
    chapter_for_context(conn, subject_id, book, chapter_id=chapter_id)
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
    if len(sent) > MAX_ATTACHMENTS:
        raise Invalid(
            f"За раз можно приложить не больше {MAX_ATTACHMENTS} файлов —"
            " это одна задача, а не весь учебник."
        )

    # Весь пакет читается во временный каталог на локальном диске и до готовой
    # задачи не покидает его. Прежде каждое вложение переезжало в постоянное
    # хранилище прямо в цикле: неподдерживаемый второй файл давал 400, задачи и
    # вложений в базе не возникало, а первый файл оставался на шаре — штатная
    # уборка ходит по строкам и таких файлов не видит.
    pieces: list[_Piece] = []
    settled: list[tuple[_Piece, str | None]] = []
    budget = MAX_ATTACHMENTS_BYTES
    # `monotonic`, а не часы: это секундомер, а не календарь, и запрет на
    # чтение календаря его не касается (см. tests/test_no_wallclock.py).
    deadline = monotonic() + MAX_ATTACHMENTS_SECONDS
    try:
        for item in sent:
            left = deadline - monotonic()
            if left <= 0:
                raise Invalid(
                    "Распознавание этих файлов заняло слишком много времени, и"
                    " остальные я уже не успею прочитать. Отправь их отдельной"
                    " задачей — или приложи меньше файлов за раз."
                )
            piece, spent = _read_upload(conn, item, budget, left, moment)
            budget -= spent
            pieces.append(piece)

        # Текст из поля и из каждого вложения — одно условие: страница
        # учебника, снимок тетради и присланный файл рассказывают про одну и ту
        # же задачу.
        condition = clip_text(
            "\n\n".join([text.strip()] + [piece.text for piece in pieces]),
            max_length=TASK_TEXT_MAX,
        )
        # Источник — то, ЧЕМ задача попала в сервис, и вложение тут сильнее
        # набранного текста: «сфотографировал и дописал пояснение» писалось как
        # "text", хотя условие собрано из распознанного снимка. Статистика
        # фото и голоса занижалась на все смешанные задачи. Отдельного значения
        # для смеси нет намеренно: `task.source` ограничен схемой тремя, а
        # различать «фото плюс подпись» и «просто фото» экранам незачем.
        source = pieces[0].kind_as_source if pieces else "text"

        # Глава, из которой ребёнок пришёл, — точнее школьной отметки: вопрос
        # бывает из пройденной главы, и тогда «текущая» относится к другой теме.
        # Без неё — текущая глава отмеченного учебника. Именно учебника: место
        # отмечают и в тетради, а правило там не написано.
        for piece in pieces:
            settled.append((piece, piece.settle(conn, moment)))
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            subject_id, book = agreeing_subject(conn, child_id, subject_id, book_id)
            chosen_chapter = chapter_for_context(conn, subject_id, book, chapter_id=chapter_id)
            source_book = book["id"] if book is not None else None
            if source_book is None and chosen_chapter is not None:
                source_book = own_chapter(conn, subject_id, chosen_chapter)["textbook_id"]
            task_id = add_task(
                conn, child_id, condition, moment, subject_id=subject_id,
                chapter_id=chosen_chapter, source=source, book_id=source_book,
                place=place, status="draft" if pieces else "ready", commit=False,
            )
            for piece, path in settled:
                add_attachment(
                    conn, task_id, kind=piece.kind, filename=piece.filename,
                    text=piece.text, path=path, moment=moment,
                )
                if path:
                    publish_original(conn, path)
            if any(path for _, path in settled):
                conn.execute("UPDATE task SET original_kept = 1 WHERE id = ?", (task_id,))
    except BaseException:
        with conn:
            _remember_to_erase(conn, [path for _, path in settled if path], moment)
        for piece in pieces[len(settled):]:
            piece.discard(conn, moment)
        if settled:
            erase_pending(conn, moment)
        raise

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

    Один путь на все входы: и задача из формы, и разбор домашки идут сюда.
    Разбор домашки прежде звал `start_session` напрямую, минуя `solve`, — в
    задаче оставался `answer = NULL`, «Проверить» отвечала «сверить нечем», и
    исход «решено» был недостижим.

    Порядок важен: сессия открывается ПЕРВОЙ, и наполняет её ровно один
    запрос — тот, что занял её `claim_new_session`. Проверки «реплик ещё нет»
    для этого не хватало: она правдива у обоих одновременных запросов, потому
    что первая реплика появляется через полторы минуты после начала работы, —
    и оба звали solver. Вызов модели не бесплатен и записывается в `llm_usage`.

    Не получилось — заявка снимается, и следующая попытка начинает разбор
    заново, а не смотрит на пустой экран.
    """
    session_id = start_session(conn, child_id, task_id, moment)
    if claim_new_session(conn, session_id, moment):
        try:
            solve(conn, task_id, moment)
            hint(conn, session_id, child_id, moment)
        except BaseException:
            release_new_session(conn, session_id)
            raise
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
    instance_key: str = Form(""),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Исправленное условие — и разбор начинается. Распознавание не повторяется.

    Переход «черновик → задача» атомарен, и это не педантизм: распознавание
    занимает до полутора минут на файл, ответ формы успевает оборваться раньше
    серверной работы, и повторное нажатие приходило на ту же задачу. Прежняя
    проверка «сессии ещё нет» и последующая вставка расходились ровно здесь.
    """
    task = _own_task(conn, task_id, account)
    _not_for_the_parent(account)
    confirm_draft(conn, task_id, task["child_id"], clip_text(text, max_length=TASK_TEXT_MAX), instance_key=instance_key)
    return _begin(conn, task["child_id"], task_id, now())


@router.post("/task/{task_id}/drop")
def drop_draft(
    task_id: int,
    instance_key: str = Form(""),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Удалить черновик вместе с вложениями: «снял не ту страницу»."""
    moment = now()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        task = _own_task(conn, task_id, account)
        if task["instance_key"] != instance_key or task["status"] != "draft":
            raise Conflict("Черновик уже изменился. Открой список черновиков заново.")
        _erase_draft(conn, task_id, instance_key, moment)
    erase_pending(conn, moment)
    checkpoint_deleted_data(conn)
    return RedirectResponse(
        f"{get_settings().base_path}/child/{task['child_id']}/ask", status_code=303
    )


def _erase_draft(conn: sqlite3.Connection, task_id: int, instance_key: str, moment) -> None:
    """Удалить черновик и поставить его файлы в очередь в той же транзакции.

    Пути собираются до `DELETE` и уходят в очередь стирания той же транзакцией:
    каскад уносит строки вложений, а файлы на шаре после этого не найти ничем.
    """
    doomed = [
        row[0]
        for row in conn.execute(
            "SELECT path FROM attachment WHERE task_id = ? AND path IS NOT NULL"
            " UNION ALL"
            " SELECT image_path FROM task WHERE id = ? AND image_path IS NOT NULL",
            (task_id, task_id),
        )
        if row[0]
    ]
    deleted = conn.execute(
        "DELETE FROM task WHERE id = ? AND instance_key = ? AND status = 'draft'",
        (task_id, instance_key),
    )
    if deleted.rowcount != 1:
        raise Conflict("Черновик уже изменился. Открой список черновиков заново.")
    _remember_to_erase(conn, doomed, moment)


def _own_task(conn: sqlite3.Connection, task_id: int, account: dict) -> sqlite3.Row:
    task = conn.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise HTTPException(status_code=404, detail="Такой задачи нет.")
    if account["role"] == "child" and account["child_id"] != task["child_id"]:
        raise HTTPException(status_code=404, detail="Такой задачи нет.")
    return task


@dataclass(frozen=True)
class _Piece:
    """Распознанное вложение: что прочитали и где лежит оригинал.

    Оригинал до публикации задачи остаётся локально или учитывается как
    временный файл на шаре. Задача и все вложения становятся видны вместе.
    """

    kind: str
    filename: str
    text: str
    staged: Path | None

    @property
    def kind_as_source(self) -> str:
        return {"image": "photo", "audio": "voice"}.get(self.kind, "text")

    def discard(self, conn: sqlite3.Connection, moment: datetime) -> None:
        if self.staged is not None:
            drop_original(self.staged, conn=conn, moment=moment)

    def settle(self, conn: sqlite3.Connection, moment) -> str | None:
        """Оставить оригинал на шаре или стереть. Возвращает путь или None."""
        if self.staged is None:
            return None
        if retention_of(conn).keep_originals:
            return keep_original(
                conn, self.staged, get_settings().files_root, self.kind, moment
            )
        drop_original(self.staged, conn=conn, moment=moment)
        return None


def _read_within(file: UploadFile, budget: int) -> bytes:
    """Прочитать вложение, не давая ему занять больше остатка бюджета.

    Читается порциями и обрывается на превышении, а не проверяется после:
    `file.file.read()` затягивал в память ВЕСЬ присланный файл, каким бы тот ни
    был, и только потом сверял размер с бюджетом. Предела на размер тела запроса
    нет ни у Apache, ни у сервера, так что на хосте со свободным гигабайтом это
    был способ уронить сервис одним запросом — тем более несколькими сразу.
    """
    data = bytearray()
    while chunk := file.file.read(1 << 20):
        data += chunk
        if len(data) > budget:
            raise Invalid(
                f"Вместе вложения тяжелее {MAX_ATTACHMENTS_BYTES // (1024 * 1024)} МБ —"
                " приложи меньше файлов или сними страницу покрупнее."
            )
    return bytes(data)


def _read_upload(
    conn: sqlite3.Connection, file: UploadFile, budget: int, seconds_left: float,
    moment: datetime,
) -> tuple[_Piece, int]:
    """Прочитать вложение тем, чем положено его виду. Возвращает (кусок, байты).

    `seconds_left` — остаток бюджета пакета, и он ограничивает само ожидание, а
    не только право начать следующий файл: иначе последний из двух файлов
    спокойно добирал своё время сверх общего предела. Разбор документа
    ограничить нечем — он считает на месте, без сети, — зато и ждать там
    нечего.

    Снимок читает локальная роль шлюза, запись — локальная служба диктовки.
    Документ разбирается в приложении.

    Файл ложится на локальный диск рядом с базой, а не сразу на шару: при
    настройке по умолчанию он живёт секунды, и писать его по CIFS только затем,
    чтобы тут же удалить, — это две сетевые операции впустую в запросном пути
    ребёнка.

    Запись голоса удаляется здесь же и всегда — так обещано в
    docs/data-lifecycle.md, и от настройки хранения это не зависит.
    """
    name = file.filename or ""
    kind = kind_of(name)
    data = _read_within(file, budget)
    staging = get_settings().db_path.parent / "incoming"
    saved = store_upload(data, name, staging, kind=kind, conn=conn, moment=moment)

    if kind == "audio":
        # Исход распознавания записывается здесь: у `transcribe` соединения
        # нет, а экран «Система» показывает состояние функции по итогам
        # настоящих операций, а не опроса по расписанию.
        try:
            spoken = transcribe(saved, timeout=seconds_left)
        except Exception:
            note(conn, "voice", ok=False, moment=now())
            raise
        finally:
            drop_original(saved, conn=conn, moment=moment)
        note(conn, "voice", ok=True, moment=now())
        return _Piece("audio", name, spoken, None), len(data)

    try:
        text = (
            read_task_from_photo(conn, saved, timeout=seconds_left)
            if kind == "image"
            else read_document(saved)
        )
    except BaseException:
        drop_original(saved, conn=conn, moment=moment)
        raise
    return _Piece(kind, name, text, saved), len(data)


@router.post("/session/{session_id}/dictate")
def dictate(
    session_id: int,
    file: UploadFile = File(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, str]:
    child_id = _session_owner(conn, session_id, account)
    _not_for_the_parent(account)
    if session_of(conn, session_id, child_id)["ended_at"]:
        raise Invalid("Этот разбор уже закончен.")
    if kind_of(file.filename or "") != "audio":
        raise Invalid("Для диктовки нужна запись голоса.")
    piece, _ = _read_upload(conn, file, DICTATION_MAX_BYTES, DICTATION_SECONDS, now())
    return {"text": clean_multiline_text(
        piece.text[:NOTE_TO_HELPER_MAX], field="Диктовка", max_length=NOTE_TO_HELPER_MAX
    )}


@router.post("/session/{session_id}/reference")
def retry_reference(session_id: int, account: dict = Depends(current_account),
                    conn: sqlite3.Connection = Depends(get_conn)) -> RedirectResponse:
    child_id = _session_owner(conn, session_id, account)
    _not_for_the_parent(account)
    session = session_of(conn, session_id, child_id)
    if session["ended_at"]:
        raise Invalid("Этот разбор уже закончен.")
    moment = now()
    if not session["task_answer"] and not reference_retry_ready(session, moment):
        raise Invalid("Сверка пока недоступна. Если эталон ещё ищется, попробуй чуть позже.")
    solve(conn, session["task_id"], moment)
    return _back_to_session(session_id)


@router.get("/child/{child_id}/prepare/{mark_id}")
def preparation_screen(request: Request, child_id: int, mark_id: int,
                       account: dict = Depends(current_account), conn: sqlite3.Connection = Depends(get_conn)):
    child = _child_or_404(conn, account, child_id)
    mark = prep.test_mark(conn, child_id, mark_id)
    plan, chapters = prep.preparation(conn, child_id, mark_id)
    choices = list(conn.execute(
        "SELECT ch.id, ch.title, b.title AS book_title, b.subject_id, s.name AS subject_name"
        " FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id JOIN subject s ON s.id = b.subject_id"
        " WHERE s.child_id = ? AND b.kind = 'textbook' AND b.outline_needs_review = 0"
        " AND ch.outline_retired = 0 ORDER BY s.name, b.id, ch.id",
        (child_id,),
    ))
    return templates.TemplateResponse(request, "preparation.html", {
        "child": child, "mark": mark, "plan": plan, "chapters": chapters,
        "subject_changed": bool(plan and mark["subject_id"] is not None and mark["subject_id"] != plan["subject_id"]),
        "choices": choices, "selected": [row["id"] for row in chapters],
        "subjects": list_subjects(conn, child_id, all_years=True),
        "days_left": (date.fromisoformat(mark["effective_date"]) - local_today()).days,
        "authenticated": True, "is_parent": account["role"] == "parent",
        "view_classes": view_classes(child), "active_page": "homework", **template_globals(),
    })


@router.post("/child/{child_id}/prepare/{mark_id}")
def configure_preparation(child_id: int, mark_id: int, subject_id: int = Form(...),
                          chapter_ids: list[int] = Form([]), account: dict = Depends(current_account),
                          conn: sqlite3.Connection = Depends(get_conn)) -> RedirectResponse:
    _child_or_404(conn, account, child_id)
    prep.save_preparation(conn, child_id, mark_id, subject_id, chapter_ids, now())
    return RedirectResponse(f"{get_settings().base_path}/child/{child_id}/prepare/{mark_id}", status_code=303)


@router.post("/child/{child_id}/prepare/{mark_id}/review/{chapter_id}")
def mark_prepared(child_id: int, mark_id: int, chapter_id: int, account: dict = Depends(current_account),
                  conn: sqlite3.Connection = Depends(get_conn)) -> RedirectResponse:
    _child_or_404(conn, account, child_id)
    _not_for_the_parent(account)
    prep.review_chapter(conn, child_id, mark_id, chapter_id, now())
    return RedirectResponse(f"{get_settings().base_path}/child/{child_id}/prepare/{mark_id}", status_code=303)


@router.get("/session/{session_id}")
def session_screen(
    request: Request,
    session_id: int,
    practice_item: int | None = None,
    practice_status: str | None = None,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    child_id = account["child_id"] if account["role"] == "child" else None
    row = conn.execute("SELECT child_id FROM session WHERE id = ?", (session_id,)).fetchone()
    if row is None or (child_id is not None and row["child_id"] != child_id):
        raise HTTPException(status_code=404, detail="Такого разбора нет.")

    session = session_of(conn, session_id, row["child_id"])
    child = conn.execute("SELECT * FROM child WHERE id = ?", (row["child_id"],)).fetchone()
    # Ребёнок открыл разбор — значит ответ взрослого он увидел, и метка
    # «Взрослый ответил» на карточке гаснет. Родитель по этой же метке видит,
    # вернулся ли ребёнок к объяснению.
    if account["role"] == "child":
        mark_parent_reply_seen(conn, session_id)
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
                    "SELECT * FROM practice_item WHERE task_id = ? ORDER BY difficulty, id",
                    (session["task_id"],),
                )
            ),
            "practice_attempts_max": PRACTICE_ATTEMPTS_MAX,
            "practice_target": PRACTICE_TARGET,
            "practice_item": practice_item,
            "practice_status": practice_status,
            "can_check": can_check,
            "dictation_max_bytes": DICTATION_MAX_BYTES,
            "dictation_seconds": DICTATION_SECONDS,
            "reference_retry_ready": reference_retry_ready(session, now()),
            "view_classes": view_classes(child),
            "authenticated": True,
            "is_parent": account["role"] == "parent",
            "active_page": "ask",
            **template_globals(),
        },
    )


AS_THE_CHILD = (
    "Это работа ученика, и записывается она ему: отвечать за него отсюда"
    " нельзя. Объяснить можно своей репликой в разборе — она помечается"
    " «Взрослый» и открывает разбор заново."
)


def _not_for_the_parent(account: dict) -> None:
    """Учебное действие родителя не должно попадать в результаты ребёнка.

    Родитель видит детские экраны целиком — так и задумано, иначе он не
    поймёт, где ребёнок буксует. Но формы на них были полностью рабочими, и
    проверка интерфейса или показ «смотри, как надо» молча увеличивали детские
    очки и мастерство: нажатие обычного «Проверить» происхождения не сохраняло
    (в отличие от реплики взрослого, которая помечена явно).
    """
    if account["role"] == "parent":
        raise Invalid(AS_THE_CHILD)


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
    # «Следующий шаг» двигает лестницу ребёнка и пишет реплику в его разбор —
    # такое же учебное действие, как ответ. Кнопку родителю экран не показывает,
    # но прямой запрос проходил: из всех детских форм без отказа оставалась она.
    _not_for_the_parent(account)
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
    _not_for_the_parent(account)
    hint(conn, session_id, _session_owner(conn, session_id, account), now(), child_note=note)
    return _back_to_session(session_id)


@router.post("/session/{session_id}/answer")
def submit_answer(
    session_id: int,
    given: str = Form(""),
    note: str = Form(""),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Сверить ответ. Поле называется `note` или `given` — это одно поле.

    На экране блок ответа один: ребёнок пишет в него мысль или готовый ответ,
    а куда это уйдёт — в разговор или на сверку — решает нажатая кнопка
    (`formaction`). Поэтому сюда приходит то же имя поля, что и в `/say`.
    Прежнее имя принимается по-прежнему: форма не единственный способ сюда
    попасть, и ломать работающий контракт ради переименования незачем.
    """
    _not_for_the_parent(account)
    answer = given.strip() or note.strip()
    if not answer:
        raise Invalid("Напиши ответ — или расскажи мысль кнопкой рядом.")
    check_answer(conn, session_id, _session_owner(conn, session_id, account), answer, now())
    return _back_to_session(session_id)


@router.post("/session/{session_id}/confused")
def confused(
    session_id: int,
    note: str = Form(""),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """«Непонятно» — счётчик для родителя и повод объяснить иначе."""
    _not_for_the_parent(account)
    child_id = _session_owner(conn, session_id, account)
    hint(
        conn,
        session_id,
        child_id,
        now(),
        child_note=note.strip() or None,
        confused=True,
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

    Источник исхода пишется явно: это самоотчёт, а не сверка, и на экране
    родителя он показывается отдельной строкой.
    """
    _not_for_the_parent(account)
    finish(
        conn,
        session_id,
        _session_owner(conn, session_id, account),
        outcome,
        now(),
        source="self_report",
    )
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


@router.post("/session/{session_id}/confirm-parent")
def parent_confirm_session(
    session_id: int,
    account: dict = Depends(require_parent),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    confirm_by_parent(conn, session_id, _session_owner(conn, session_id, account), now())
    return _back_to_session(session_id)


@router.post("/session/{session_id}/reference-override")
def parent_override_reference(
    session_id: int,
    answer: str = Form(...),
    account: dict = Depends(require_parent),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    override_reference(conn, session_id, _session_owner(conn, session_id, account), answer)
    return _back_to_session(session_id)


@router.post("/session/{session_id}/practice")
def build_practice(
    session_id: int,
    fill: bool = Form(False),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    child_id = _session_owner(conn, session_id, account)
    _not_for_the_parent(account)
    session = session_of(conn, session_id, child_id)
    previous = conn.execute("SELECT COUNT(*) FROM practice_item WHERE task_id = ?", (session["task_id"],)).fetchone()[0]
    items = make_practice(conn, session["task_id"], now(), fill=fill)
    status = "empty" if not items else "unchanged" if len(items) == previous else "ready"
    return _back_to_session(session_id, practice_status=status)


@router.get("/child/{child_id}/homework")
def homework_screen(
    request: Request,
    child_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Что задано. Разбор открывается прямо из карточки задания."""
    child = _child_or_404(conn, account, child_id)
    subjects = list_subjects(conn, child_id)
    chapters_of = current_chapters_by_subject(conn, child_id, subjects[0]["year"]) if subjects else {}
    return templates.TemplateResponse(
        request,
        "homework.html",
        {
            "child": child,
            "homework": list_homework(conn, child_id),
            "subjects": subjects,
            # Тест составляется по ОДНОЙ главе: при нескольких отмеченных
            # ученик выбирает, по какой именно. Прежде названия склеивались в
            # строку, а результаты всех вопросов приписывались первой главе.
            "chapters_of": chapters_of,
            "today": local_today().isoformat(),
            # Короткий список, но не обрыв: полный лежит в истории.
            "quizzes": list_quizzes(conn, child_id),
            "quizzes_total": count_quizzes(conn, child_id),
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
    """Разобрать домашку с помощником: задание становится задачей разбора.

    Тот же путь, что у обычной задачи (`_begin`), а не свой укороченный.
    Прежде здесь звался `start_session` напрямую: `solve` пропускался, текущая
    глава не подставлялась, и разбор выходил без эталона и без учебника —
    «Проверить» отвечала «сверить нечем», мастерство падало в «Общие задачи», а
    каждое повторное нажатие заводило ещё одну задачу и переписывало
    единственную связь домашки с разбором.
    """
    _child_or_404(conn, account, child_id)
    _not_for_the_parent(account)
    moment = now()
    task_id = task_for_homework(conn, homework_id, child_id, moment)
    return _begin(conn, child_id, task_id, moment)


@router.post("/homework/{homework_id}/edit")
def edit_homework(
    homework_id: int,
    child_id: int = Form(...),
    due_date: str = Form(...),
    text: str = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Поправить срок и текст задания: учитель перенёс, ребёнок записал неточно."""
    _child_or_404(conn, account, child_id)
    update_homework(conn, homework_id, child_id, due_date, text)
    return RedirectResponse(
        f"{get_settings().base_path}/child/{child_id}/homework", status_code=303
    )


@router.post("/child/{child_id}/quiz")
def create_quiz(
    child_id: int,
    subject_id: int = Form(...),
    chapter_id: int | None = Form(None),
    preparation_mark_id: int | None = Form(None),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    _child_or_404(conn, account, child_id)
    _not_for_the_parent(account)
    quiz_id = make_quiz(
        conn, child_id, subject_id, now(), chapter_id=chapter_id, preparation_mark_id=preparation_mark_id,
    )
    return RedirectResponse(
        f"{get_settings().base_path}/quiz/{quiz_id}", status_code=303
    )


@router.post("/child/{child_id}/repeat/{topic_id}")
def repeat_topic(
    child_id: int,
    topic_id: int,
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Повторить просроченную тему — тестом по той же главе.

    До этого «Повторить сегодня» был списком названий без единого действия:
    `make_quiz` умел только текущую главу, а не ту, которую пора освежить, и
    цикл «получить задание по старой теме → повторить → назначить следующий
    срок» интерфейсом не замыкался.
    """
    _child_or_404(conn, account, child_id)
    _not_for_the_parent(account)
    topic = topic_of(conn, child_id, topic_id)
    if topic["chapter_id"] is None and not topic["general"]:
        raise Invalid("Главы этой темы уже нет. Сначала восстановите материал темы.")
    quiz_id = make_quiz(
        conn,
        child_id,
        topic["subject_id"],
        now(),
        chapter_id=topic["chapter_id"],
        pick_current=False,
        topic_id=topic_id,
    )
    return RedirectResponse(f"{get_settings().base_path}/quiz/{quiz_id}", status_code=303)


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
    items = quiz_items(conn, quiz_id)
    # Отвеченное считается отдельно от верного: «0 из 5» в неначатом тесте
    # результатом не является, а экран показывал именно его.
    answered = [item for item in items if item["answered_at"] is not None or item["correct"] is not None]
    graded = [item for item in answered if item["correct"] is not None]
    where = conn.execute(
        "SELECT s.name AS subject_name, ch.title AS chapter_title, ch.id AS chapter_id"
        " FROM quiz q LEFT JOIN subject s ON s.id = q.subject_id"
        " LEFT JOIN chapter ch ON ch.id = q.chapter_id WHERE q.id = ?",
        (quiz_id,),
    ).fetchone()
    return templates.TemplateResponse(
        request,
        "quiz.html",
        {
            "child": child,
            "quiz": row,
            "items": items,
            "right_ones": right_ones,
            "answered": len(answered),
            "wrong": [item for item in graded if not item["correct"]],
            "graded": len(graded),
            "can_check": can_check,
            "subject_name": where["subject_name"] if where else None,
            "chapter_title": where["chapter_title"] if where else None,
            "chapter_id": where["chapter_id"] if where else None,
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
    _not_for_the_parent(account)
    answer_quiz_item(conn, item_id, row["child_id"], given, local_today())
    return RedirectResponse(f"{get_settings().base_path}/quiz/{quiz_id}", status_code=303)


@router.post("/quiz/item/{item_id}/skip")
def skip_quiz_item(
    item_id: int,
    quiz_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    _not_for_the_parent(account)
    skip_uncheckable_item(conn, quiz_id, item_id, account["child_id"], local_today())
    return RedirectResponse(f"{get_settings().base_path}/quiz/{quiz_id}", status_code=303)


@router.post("/quiz/item/{item_id}/discuss")
def discuss_quiz_item(
    item_id: int,
    quiz_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Разобрать вопрос, на который ответ не сошёлся. Итог теста не меняется."""
    row = conn.execute("SELECT child_id FROM quiz WHERE id = ?", (quiz_id,)).fetchone()
    if row is None or (
        account["role"] == "child" and account["child_id"] != row["child_id"]
    ):
        raise HTTPException(status_code=404, detail="Такого теста нет.")
    _not_for_the_parent(account)
    child_id = int(row["child_id"])
    moment = now()
    task_id = task_for_quiz_item(conn, item_id, child_id, moment)
    return _begin(conn, child_id, task_id, moment)


@router.post("/practice/{item_id}")
def answer_one(
    item_id: int,
    given: str = Form(...),
    session_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    _not_for_the_parent(account)
    answer_practice(conn, item_id, _session_owner(conn, session_id, account), given, local_today())
    return _back_to_session(session_id, practice_item=item_id)


@router.post("/practice/{item_id}/discuss")
def discuss_one(
    item_id: int,
    session_id: int = Form(...),
    account: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    """Разобрать именно это похожее задание, а не исходную задачу.

    Повторное нажатие открывает тот же разбор, а не заводит второй.
    """
    child_id = _session_owner(conn, session_id, account)
    _not_for_the_parent(account)
    moment = now()
    task_id = task_for_practice_item(conn, item_id, child_id, moment)
    return _begin(conn, child_id, task_id, moment)
