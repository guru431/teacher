"""Удаление записей родительского раздела: что именно уйдёт и как это сказать.

Каскады описаны в схеме (`ON DELETE CASCADE`), поэтому одна строка `DELETE` по
ученику уносит его предметы, учебники, главы и вход. Родитель должен видеть это
до нажатия, а не после — восстанавливать придётся из ночной копии, потеряв
вместе с ошибкой и всё, что сделано за день.

Виды перечислены здесь списком, а не собираются по схеме: заголовок и фразы
пишутся для человека («учебников: 5»), а `PRAGMA foreign_key_list` даёт имена
таблиц. Список короткий и меняется вместе с формами, которые эти записи заводят.
"""

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

from app.db import checkpoint_deleted_data
from app.errors import Conflict, NotFound

log = logging.getLogger("teacher.deletion")

# Сколько времени отсутствие файла ещё не считается доказательством стирания.
# Перенос оригинала на шару ограничен дедлайном (`SHARE_TIMEOUT` — две
# секунды), но дедлайн прекращает ОЖИДАНИЕ, а не работу потока: тот дописывает
# файл позже. Если задание закрыть в этот промежуток, оригинал появится на шаре
# без единой ссылки на себя — уборка ходит по строкам и такого файла не видит
# никогда. Десять минут — с большим запасом на самое тяжёлое вложение (25 МБ)
# по медленной CIFS; всё это время задание просто ждёт следующей уборки.
FILE_MAY_APPEAR = timedelta(minutes=10)
FILE_STAGING_LEASE = timedelta(hours=1)


class LastParent(Conflict):
    """Удаляют единственный родительский вход — 409 с понятным текстом."""


class DeletionChanged(Conflict):
    """Данные изменились после показа подтверждения."""


@dataclass(frozen=True)
class Kind:
    what: str
    """Родительный падеж для заголовка: «Удалить ученика?»"""

    table: str
    title_sql: str
    """SELECT одной колонки — как назвать запись на экране подтверждения."""

    dependants: tuple[tuple[str, str], ...] = ()
    """(что это, SELECT COUNT(*) с одним параметром). Ноль не показывается."""

    files_sql: str | None = None
    """SELECT путей к файлам, которые уходят вместе с записью. Один параметр.

    Каскады в схеме уносят строки, но не файлы: снимок тетради и PDF учебника
    лежат на шаре, и после удаления ученика они оставались там навсегда, уже
    ни на что не ссылаясь. `purge_media` и `forget_child_media` их не находят —
    те ходят по строкам, которых больше нет.
    """


_BOOK_DEPENDANTS = (
    ("глав", "SELECT COUNT(*) FROM chapter WHERE textbook_id = ?"),
    ("страниц текста", "SELECT COUNT(*) FROM book_page WHERE textbook_id = ?"),
    ("тем останется без главы", "SELECT COUNT(*) FROM topic WHERE chapter_id IN (SELECT id FROM chapter WHERE textbook_id = ?)"),
    ("задач останется без главы", "SELECT COUNT(*) FROM task WHERE chapter_id IN (SELECT id FROM chapter WHERE textbook_id = ?)"),
    ("задач останется без книги", "SELECT COUNT(*) FROM task WHERE book_id = ?"),
    ("домашних заданий останется без книги", "SELECT COUNT(*) FROM homework WHERE book_id = ?"),
    ("тестов останется без главы", "SELECT COUNT(*) FROM quiz WHERE chapter_id IN (SELECT id FROM chapter WHERE textbook_id = ?)"),
    ("связей тетрадей останется без учебника", "SELECT COUNT(*) FROM textbook WHERE companion_of = ?"),
    ("глав в подготовке к контрольным", "SELECT COUNT(*) FROM preparation_chapter WHERE chapter_id IN (SELECT id FROM chapter WHERE textbook_id = ?)"),
)
_CHAPTER_TREE = "(WITH RECURSIVE tree(id) AS (SELECT id FROM chapter WHERE id = ? UNION SELECT ch.id FROM chapter ch JOIN tree ON ch.parent_id = tree.id) SELECT id FROM tree)"


KINDS: dict[str, Kind] = {
    "child": Kind(
        what="ученика",
        table="child",
        title_sql="SELECT name FROM child WHERE id = ?",
        dependants=(
            ("предметов", "SELECT COUNT(*) FROM subject WHERE child_id = ?"),
            (
                "учебников",
                "SELECT COUNT(*) FROM textbook b JOIN subject s ON s.id = b.subject_id"
                " WHERE s.child_id = ?",
            ),
            (
                "глав",
                "SELECT COUNT(*) FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
                " JOIN subject s ON s.id = b.subject_id WHERE s.child_id = ?",
            ),
            ("входов ребёнка", "SELECT COUNT(*) FROM account WHERE child_id = ?"),
            ("периодов расписания", "SELECT COUNT(*) FROM schedule_period WHERE child_id = ?"),
            # Разборы, снимки и домашние задания — то главное, что теряет
            # родитель, и именно о нём экран подтверждения молчал: он честно
            # перечислял «предметов: 5» и умалчивал про историю занятий.
            ("разборов с помощником", "SELECT COUNT(*) FROM session WHERE child_id = ?"),
            (
                "снимков и записей",
                "SELECT COUNT(*) FROM attachment a JOIN task t ON t.id = a.task_id"
                " WHERE t.child_id = ?",
            ),
            ("домашних заданий", "SELECT COUNT(*) FROM homework WHERE child_id = ?"),
            ("тестов", "SELECT COUNT(*) FROM quiz WHERE child_id = ?"),
            ("меток расписания", "SELECT COUNT(*) FROM lesson_mark WHERE child_id = ?"),
        ),
        files_sql="SELECT image_path FROM task WHERE child_id = ? AND image_path IS NOT NULL"
        " UNION ALL"
        " SELECT a.path FROM attachment a JOIN task t ON t.id = a.task_id"
        " WHERE t.child_id = ? AND a.path IS NOT NULL"
        " UNION ALL"
        " SELECT b.file_path FROM textbook b JOIN subject s ON s.id = b.subject_id"
        " WHERE s.child_id = ? AND b.file_path IS NOT NULL"
        # Книгу, продолженную в следующем году, держат две записи с одним
        # файлом. Стираем его только тогда, когда ни одна оставшаяся строка на
        # него не ссылается.
        " AND NOT EXISTS (SELECT 1 FROM textbook o JOIN subject os ON os.id = o.subject_id"
        "  WHERE o.file_path = b.file_path AND os.child_id <> s.child_id)",
    ),
    # Учитель — единственный, чьё удаление ничего не уносит: `ON DELETE SET NULL`
    # оставляет предметы на месте, но без учителя. Так и написано.
    "teacher": Kind(
        what="учителя",
        table="teacher",
        title_sql="SELECT full_name FROM teacher WHERE id = ?",
        dependants=(
            (
                "предметов останутся без учителя",
                "SELECT COUNT(*) FROM subject WHERE teacher_id = ?",
            ),
            ("уроков останется без своего учителя", "SELECT COUNT(*) FROM schedule_slot WHERE teacher_id = ?"),
            ("разовых изменений останется без своего учителя", "SELECT COUNT(*) FROM schedule_override WHERE new_teacher_id = ?"),
        ),
    ),
    "subject": Kind(
        what="предмет",
        table="subject",
        title_sql="SELECT name FROM subject WHERE id = ?",
        dependants=(
            ("учебников", "SELECT COUNT(*) FROM textbook WHERE subject_id = ?"),
            (
                "глав",
                "SELECT COUNT(*) FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
                " WHERE b.subject_id = ?",
            ),
            ("уроков в расписании", "SELECT COUNT(*) FROM schedule_slot WHERE subject_id = ?"),
            ("домашних заданий", "SELECT COUNT(*) FROM homework WHERE subject_id = ?"),
            ("тем с результатами", "SELECT COUNT(*) FROM topic WHERE subject_id = ?"),
            ("тестов останется без предмета", "SELECT COUNT(*) FROM quiz WHERE subject_id = ?"),
            ("задач останется без предмета", "SELECT COUNT(*) FROM task WHERE subject_id = ?"),
            ("отмен, переносов и разовых уроков", "SELECT COUNT(*) FROM schedule_override WHERE new_subject_id = ?1 OR slot_id IN (SELECT id FROM schedule_slot WHERE subject_id = ?1)"),
            ("меток уроков", "SELECT COUNT(*) FROM lesson_mark WHERE slot_id IN (SELECT id FROM schedule_slot WHERE subject_id = ?)"),
            ("подготовок к контрольным", "SELECT COUNT(*) FROM preparation WHERE subject_id = ?"),
        ),
        files_sql="SELECT b.file_path FROM textbook b"
        " WHERE b.subject_id = ? AND b.file_path IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM textbook o WHERE o.file_path = b.file_path"
        "  AND o.subject_id <> b.subject_id)",
    ),
    "period": Kind(
        what="период расписания",
        table="schedule_period",
        title_sql="SELECT name FROM schedule_period WHERE id = ?",
        dependants=(
            ("уроков в сетке", "SELECT COUNT(*) FROM schedule_slot WHERE period_id = ?"),
            ("отмен и переносов", "SELECT COUNT(*) FROM schedule_override WHERE slot_id IN (SELECT id FROM schedule_slot WHERE period_id = ?)"),
            ("меток уроков", "SELECT COUNT(*) FROM lesson_mark WHERE slot_id IN (SELECT id FROM schedule_slot WHERE period_id = ?)"),
            ("подготовок к контрольным", "SELECT COUNT(*) FROM preparation WHERE mark_id IN (SELECT id FROM lesson_mark WHERE slot_id IN (SELECT id FROM schedule_slot WHERE period_id = ?))"),
        ),
    ),
    # Слот уносит с собой свои замены: отмена урока, которого больше нет в
    # сетке, ни на что не ссылается и на экране выглядит уроком-призраком.
    "slot": Kind(
        what="урок из расписания",
        table="schedule_slot",
        title_sql="SELECT sub.name FROM schedule_slot s"
        " JOIN subject sub ON sub.id = s.subject_id WHERE s.id = ?",
        dependants=(
            ("отмен и переносов", "SELECT COUNT(*) FROM schedule_override WHERE slot_id = ?"),
            ("меток уроков", "SELECT COUNT(*) FROM lesson_mark WHERE slot_id = ?"),
            ("подготовок к контрольным", "SELECT COUNT(*) FROM preparation WHERE mark_id IN (SELECT id FROM lesson_mark WHERE slot_id = ?)"),
        ),
    ),
    "override": Kind(
        what="изменение в расписании",
        table="schedule_override",
        title_sql=(
            "SELECT o.date || ' · ' || COALESCE(src.name, dest.name, 'урок')"
            " || COALESCE(' №' || sl.lesson_no, '')"
            " || COALESCE(' · ' || sl.time_from || COALESCE('–' || sl.time_to, ''), '')"
            " || CASE o.action WHEN 'cancelled' THEN ' · отмена' WHEN 'moved' THEN ' · перенос'"
            " ELSE ' · разовый урок' END"
            " || COALESCE(CASE WHEN src.id IS NOT NULL THEN ' · предмет: ' || dest.name END, '')"
            " || COALESCE(' · новая дата ' || o.new_date, '')"
            " || COALESCE(' · №' || o.new_lesson_no, '')"
            " || COALESCE(' · ' || o.new_time_from || COALESCE('–' || o.new_time_to, ''), '')"
            " || COALESCE(' · каб. ' || o.new_room, '')"
            " || COALESCE(' · учитель: ' || t.full_name, '')"
            " FROM schedule_override o LEFT JOIN schedule_slot sl ON sl.id = o.slot_id"
            " LEFT JOIN subject src ON src.id = sl.subject_id"
            " LEFT JOIN subject dest ON dest.id = o.new_subject_id"
            " LEFT JOIN teacher t ON t.id = o.new_teacher_id WHERE o.id = ?"
        ),
    ),
    "mark": Kind(
        what="метку расписания",
        table="lesson_mark",
        title_sql=(
            "SELECT date || ' · ' || COALESCE(NULLIF(text, ''),"
            " CASE kind WHEN 'test' THEN 'Контрольная' WHEN 'bring' THEN 'Взять с собой'"
            " ELSE 'Заметка' END) FROM lesson_mark WHERE id = ?"
        ),
        dependants=(
            ("планов подготовки", "SELECT COUNT(*) FROM preparation WHERE mark_id = ?"),
            ("глав в планах", "SELECT COUNT(*) FROM preparation_chapter c JOIN preparation p ON p.id = c.preparation_id WHERE p.mark_id = ?"),
            ("отметок повторения", "SELECT COUNT(*) FROM preparation_chapter c JOIN preparation p ON p.id = c.preparation_id WHERE p.mark_id = ? AND c.reviewed_at IS NOT NULL"),
        ),
    ),
    "textbook": Kind(
        what="учебник",
        table="textbook",
        title_sql="SELECT title FROM textbook WHERE id = ?",
        dependants=_BOOK_DEPENDANTS,
        files_sql="SELECT b.file_path FROM textbook b"
        " WHERE b.id = ? AND b.file_path IS NOT NULL"
        # Та же книга, продолженная в следующем году, делит файл с этой
        # записью: стираем его только без оставшихся ссылок.
        " AND NOT EXISTS (SELECT 1 FROM textbook o WHERE o.file_path = b.file_path"
        "  AND o.id <> b.id)",
    ),
    # Та же таблица, другое слово: «Удалить учебник?» над рабочей тетрадью
    # родитель читает как ошибку и жмёт «отмена».
    "workbook": Kind(
        what="рабочую тетрадь",
        table="textbook",
        title_sql="SELECT title FROM textbook WHERE id = ?",
        dependants=_BOOK_DEPENDANTS,
        files_sql="SELECT b.file_path FROM textbook b"
        " WHERE b.id = ? AND b.file_path IS NOT NULL"
        # Та же книга, продолженная в следующем году, делит файл с этой
        # записью: стираем его только без оставшихся ссылок.
        " AND NOT EXISTS (SELECT 1 FROM textbook o WHERE o.file_path = b.file_path"
        "  AND o.id <> b.id)",
    ),
    # И третье слово той же таблицы: «Удалить учебник?» над сборником тестов
    # читается так же неверно, как над тетрадью.
    "tests": Kind(
        what="сборник тестов",
        table="textbook",
        title_sql="SELECT title FROM textbook WHERE id = ?",
        dependants=_BOOK_DEPENDANTS,
        files_sql="SELECT b.file_path FROM textbook b"
        " WHERE b.id = ? AND b.file_path IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM textbook o WHERE o.file_path = b.file_path"
        "  AND o.id <> b.id)",
    ),
    "chapter": Kind(
        what="главу",
        table="chapter",
        title_sql="SELECT title FROM chapter WHERE id = ?",
        dependants=(
            ("вложенных глав", f"SELECT COUNT(*) - 1 FROM chapter WHERE id IN {_CHAPTER_TREE}"),
            ("тем останется без главы", f"SELECT COUNT(*) FROM topic WHERE chapter_id IN {_CHAPTER_TREE}"),
            ("задач останется без главы", f"SELECT COUNT(*) FROM task WHERE chapter_id IN {_CHAPTER_TREE}"),
            ("тестов останется без главы", f"SELECT COUNT(*) FROM quiz WHERE chapter_id IN {_CHAPTER_TREE}"),
            ("закладок чтения будет сброшено", f"SELECT COUNT(*) FROM textbook WHERE last_chapter_id IN {_CHAPTER_TREE}"),
            ("глав в подготовке к контрольным", f"SELECT COUNT(*) FROM preparation_chapter WHERE chapter_id IN {_CHAPTER_TREE}"),
        ),
    ),
    "account": Kind(
        what="вход",
        table="account",
        title_sql="SELECT login FROM account WHERE id = ?",
    ),
    # Один разбор, а не вся история и не ученик целиком. Ребёнок сфотографировал
    # не ту страницу — с фамилией одноклассника или страницей дневника, — и
    # родителю нужно убрать именно это, не трогая остального.
    "session": Kind(
        what="разбор",
        table="session",
        title_sql="SELECT t.text FROM session s JOIN task t ON t.id = s.task_id"
        " WHERE s.id = ?",
        dependants=(
            ("реплик", "SELECT COUNT(*) FROM message WHERE session_id = ?"),
            # Снимки считаются только те, что действительно уйдут: задачу может
            # держать другой разбор или домашка, и тогда её вложения остаются.
            # Экран, обещавший удалить их безусловно, обещал не то.
            (
                "снимков и записей",
                "SELECT COUNT(*) FROM attachment a JOIN session s ON s.task_id = a.task_id"
                " WHERE s.id = ?"
                " AND (SELECT COUNT(*) FROM session o WHERE o.task_id = s.task_id) = 1"
                " AND NOT EXISTS (SELECT 1 FROM homework h WHERE h.task_id = s.task_id)",
            ),
            # Что останется и почему: условие задачи переживает удаление
            # разбора, если его держит второй разбор или домашка.
            (
                "других разборов этой задачи останется",
                "SELECT COUNT(*) FROM session o JOIN session s ON s.task_id = o.task_id"
                " WHERE s.id = ? AND o.id <> s.id",
            ),
            (
                "домашних заданий ссылаются на эту задачу",
                "SELECT COUNT(*) FROM homework h JOIN session s ON s.task_id = h.task_id"
                " WHERE s.id = ?",
            ),
        ),
        # `files_sql` у разбора нет намеренно: снимок и распознанный документ
        # принадлежат ЗАДАЧЕ, а её могут держать второй разбор или домашка.
        # Файлы уходят только вместе с самой задачей — см. `_files_of`.
    ),
}


def _kind(kind: str) -> Kind:
    if kind not in KINDS:
        raise NotFound("Такой записи нет.")
    return KINDS[kind]


def describe_deletion(
    conn: sqlite3.Connection, kind: str, record_id: int
) -> tuple[Kind, str, list[str]]:
    """(вид, название записи, перечень того, что уйдёт вместе с ней)."""
    described = _kind(kind)
    row = conn.execute(described.title_sql, (record_id,)).fetchone()
    if row is None:
        raise NotFound("Такой записи нет.")
    losses = []
    for label, counting in described.dependants:
        count = conn.execute(counting, (record_id,)).fetchone()[0]
        if count:
            losses.append(f"{label}: {count}")
    return described, row[0], losses


def record_identity(conn: sqlite3.Connection, table: str, record_id: int) -> str:
    row = conn.execute(
        "SELECT token FROM deletion_identity WHERE table_name = ? AND record_id = ?",
        (table, record_id),
    ).fetchone()
    if row is None:
        raise NotFound("Такой записи нет.")
    return row["token"]


def confirmation_stamp(*snapshot: object) -> str:
    return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")).hexdigest()


def deletion_preview(
    conn: sqlite3.Connection, kind: str, record_id: int
) -> tuple[Kind, str, list[str], str]:
    described, title, losses = describe_deletion(conn, kind, record_id)
    instance = record_identity(conn, described.table, record_id)
    row = conn.execute(f"SELECT * FROM {described.table} WHERE id = ?", (record_id,)).fetchone()
    orphan_task = _task_left_alone(conn, record_id) if kind == "session" else None
    files = _files_of(conn, described, record_id, orphan_task=orphan_task)
    stamp = confirmation_stamp(kind, instance, list(row), title, losses, sorted(files))
    return described, title, losses, stamp


def delete_record(
    conn: sqlite3.Connection, kind: str, record_id: int, moment: datetime,
    *, stamp: str | None = None,
) -> None:
    """Удалить запись. Каскады доделывает сама база — на то они и в схеме.

    Имя таблицы подставляется в SQL, потому что параметром его подставить
    нельзя; берётся оно из `KINDS`, а не из запроса, поэтому в строку попадает
    только то, что написано в этом файле.

    Родительский вход проверяется на «последний» здесь же, в одной транзакции с
    удалением: проверка снаружи разошлась бы с удалением на двух одновременных
    запросах, и семья осталась бы без входа в настройки — заводится он только
    командой на сервере.
    """
    described = _kind(kind)

    with conn:
        # `BEGIN IMMEDIATE` — не украшение: `with conn` открывает транзакцию
        # только на первой записи, поэтому оба одновременных удаления успевали
        # прочитать «второй родитель ещё есть» до первого DELETE, и семья
        # оставалась без единого родительского входа. Блокировка берётся ДО
        # чтения и держится до фиксации.
        conn.execute("BEGIN IMMEDIATE")
        # Пути собираются ДО удаления: после `DELETE` строк, из которых их
        # можно прочитать, уже нет, и файл остался бы на шаре навсегда, ни на
        # что не ссылаясь. Сами файлы стираются после успешной транзакции —
        # удалённый файл при откате не вернуть, а строку вернуть можно.
        orphan_task = _task_left_alone(conn, record_id) if kind == "session" else None
        doomed = _files_of(conn, described, record_id, orphan_task=orphan_task)
        if kind == "account":
            # Вход ученика — часть самого ученика, а не отдельная запись рядом с
            # ним: заводятся они вместе, и удалить вход отдельно значило бы
            # вернуть ровно то состояние, которого больше не бывает, — ученика,
            # в которого нельзя войти. Уходит он вместе с учеником, каскадом.
            if _is_child_account(conn, record_id):
                raise Conflict(
                    "Вход ученика удаляется вместе с самим учеником. Чтобы закрыть"
                    " доступ, смените пароль или завершите все входы."
                )
            if last_parent_account(conn, record_id):
                raise LastParent(
                    "Это единственный родительский вход. Без него в настройки больше"
                    " не попасть — сначала заведите второй."
                )
        if stamp is not None and stamp != deletion_preview(conn, kind, record_id)[3]:
            raise DeletionChanged("Запись изменилась. Проверьте обновлённый список перед удалением.")
        affected = []
        if kind == "override":
            change = conn.execute("SELECT child_id, date, new_date FROM schedule_override WHERE id = ?", (record_id,)).fetchone()
            if change:
                affected.append(change)
        elif kind == "subject":
            affected = list(conn.execute(
                "SELECT child_id, date, new_date FROM schedule_override WHERE new_subject_id = ?",
                (record_id,),
            ))
        removed = conn.execute(f"DELETE FROM {described.table} WHERE id = ?", (record_id,))
        if removed.rowcount != 1:
            raise NotFound("Такой записи нет.")
        if affected:
            from app.schedule.store import refuse_schedule_conflicts
            for child_id in {row["child_id"] for row in affected}:
                stamps = {stamp for row in affected if row["child_id"] == child_id for stamp in (row["date"], row["new_date"]) if stamp}
                refuse_schedule_conflicts(conn, child_id, extra_dates=stamps)
        # Задача, оставшаяся без единого разбора, — это условие, которое больше
        # никто не откроет, вместе со снимком тетради. Она уходит следом, и
        # каскад уносит её вложения и похожие задания.
        if orphan_task is not None:
            conn.execute("DELETE FROM task WHERE id = ?", (orphan_task,))
        # Задание на стирание пишется в ТОЙ ЖЕ транзакции, что удаляет данные:
        # файлы стираются после неё, и `OSError` (нет прав, отвалилась шара)
        # прежде только уходил в журнал — строк, из которых путь можно узнать
        # снова, уже не было, и файл оставался на шаре навсегда.
        _remember_to_erase(conn, doomed, moment)

    erase_pending(conn, moment)
    if kind in {"account", "child", "session"}:
        checkpoint_deleted_data(conn)


def _files_of(
    conn: sqlite3.Connection,
    described: Kind,
    record_id: int,
    *,
    orphan_task: int | None = None,
) -> list[str]:
    """Файлы, уходящие вместе с записью. Чужие файлы остаются на месте.

    У разбора файлов нет собственных: снимок и распознанный документ висят на
    ЗАДАЧЕ, а её могут держать второй разбор или домашка. Прежде `_files_of`
    собирал их безусловно: удаление одного из двух разборов одной задачи стирало
    снимок, а второй разбор и вложение со старым путём оставались.
    """
    if described.table == "session":
        if orphan_task is None:
            return []
        return [
            row[0]
            for row in conn.execute(
                "SELECT path FROM attachment WHERE task_id = ? AND path IS NOT NULL"
                " UNION ALL"
                " SELECT image_path FROM task WHERE id = ? AND image_path IS NOT NULL",
                (orphan_task, orphan_task),
            )
            if row[0]
        ]
    if described.files_sql is None:
        return []
    params = (record_id,) * described.files_sql.count("?")
    return [row[0] for row in conn.execute(described.files_sql, params) if row[0]]


def _remember_to_erase(
    conn: sqlite3.Connection, paths: list[str], moment: datetime
) -> None:
    """Поставить файлы в очередь на стирание.

    Момент приходит аргументом, как и везде в проекте. Прежде метку ставил сам
    SQLite своей функцией текущего времени — в обход `app/clock.py` и мимо
    теста, который ищет только вызовы Python. Время получалось неподменяемым, а
    формат метки — чужим: `YYYY-MM-DD HH:MM:SS` вместо ISO с зоной, как во всей
    остальной базе.
    """
    for path in paths:
        conn.execute(
            "INSERT INTO pending_file_delete (path, created_at) VALUES (?, ?)"
            " ON CONFLICT(path) DO UPDATE SET"
            " created_at = excluded.created_at, available_at = NULL",
            (path, moment.isoformat()),
        )


def register_file_lease(conn: sqlite3.Connection, path: Path, moment: datetime) -> None:
    """Записать путь до копирования, чтобы уборка знала о нём после сбоя."""
    with conn:
        conn.execute(
            "INSERT INTO pending_file_delete (path, created_at, available_at) VALUES (?, ?, ?)",
            (str(path), moment.isoformat(), (moment + FILE_STAGING_LEASE).isoformat()),
        )


def publish_file_lease(
    conn: sqlite3.Connection, path: str | Path, *, moment: datetime | None = None,
) -> None:
    """Снять регистрацию в транзакции, которая прикрепляет файл."""
    stamp = moment.isoformat() if moment is not None else None
    published = conn.execute(
        "DELETE FROM pending_file_delete WHERE path = ? AND available_at IS NOT NULL"
        " AND (? IS NULL OR available_at > ?)",
        (str(path), stamp, stamp),
    )
    if moment is not None and published.rowcount != 1:
        raise Conflict("Время загрузки файла истекло. Приложите его ещё раз.")


def pending_erasures(conn: sqlite3.Connection, moment: datetime | None = None) -> int:
    """Размер очереди, а с моментом — число файлов, доступных к повтору."""
    if moment is None:
        return conn.execute("SELECT COUNT(*) FROM pending_file_delete").fetchone()[0]
    return conn.execute(
        "SELECT COUNT(*) FROM pending_file_delete WHERE available_at IS NULL"
        " OR available_at <= ?", (moment.isoformat(),),
    ).fetchone()[0]


def _task_left_alone(conn: sqlite3.Connection, session_id: int) -> int | None:
    """Задача этого разбора, если других разборов у неё нет и домашка её не держит."""
    row = conn.execute(
        "SELECT t.id FROM task t JOIN session s ON s.task_id = t.id WHERE s.id = ?"
        " AND (SELECT COUNT(*) FROM session WHERE task_id = t.id) = 1"
        " AND NOT EXISTS (SELECT 1 FROM homework WHERE task_id = t.id)",
        (session_id,),
    ).fetchone()
    return int(row["id"]) if row is not None else None


def erase_pending(
    conn: sqlite3.Connection, moment: datetime, *, limit: int = 200
) -> int:
    """Стереть файлы из очереди с коротким дедлайном в запросном пути."""
    removed, _ = _erase_batch(conn, moment, limit=limit)
    return removed


def drain_pending(conn: sqlite3.Connection, moment: datetime, *, budget: float) -> int:
    """За ночной прогон попробовать каждое доступное задание один раз."""
    from time import monotonic

    due = monotonic() + budget
    removed = 0
    while (left := due - monotonic()) > 0:
        count, complete = _erase_batch(conn, moment, timeout=left / 2, skip_tried=True)
        removed += count
        if not complete:
            break
    return removed


def _erase_batch(
    conn: sqlite3.Connection, moment: datetime, *, limit: int = 200,
    timeout: float | None = None, skip_tried: bool = False,
) -> tuple[int, bool]:
    """Вернуть число удалённых записей и признак завершённой пачки."""
    from app.health import with_deadline

    stamp = moment.isoformat()
    jobs = list(
        conn.execute(
            "SELECT id, path, created_at FROM pending_file_delete"
            " WHERE (available_at IS NULL OR available_at <= ?)"
            " AND (? = 0 OR last_try_at IS NULL OR last_try_at < ?)"
            " ORDER BY last_try_at IS NOT NULL, last_try_at, attempts, id LIMIT ?",
            (stamp, skip_tried, stamp, limit),
        )
    )
    if not jobs:
        return 0, False
    settled = (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC) - FILE_MAY_APPEAR
    done: set[int] = set()
    attempted: set[int] = set()
    stopped = False
    lock = Lock()

    def unlink_all() -> bool:
        for job in jobs:
            with lock:
                if stopped:
                    return False
                attempted.add(job["id"])
            if _erase_file(job, settled):
                with lock:
                    done.add(job["id"])
        return True

    # При зависшем unlink не запускаем другой поток с тем же назначением.
    if timeout is None:
        complete = with_deadline("delete-files", unlink_all, False)
    else:
        complete = with_deadline("delete-files", unlink_all, False, timeout=timeout)
    with lock:
        stopped = True
        erased = sorted(done)
        left = sorted(attempted - done)
    removed = 0
    with conn:
        if erased:
            marks = ", ".join("?" * len(erased))
            removed = conn.execute(
                f"DELETE FROM pending_file_delete WHERE id IN ({marks})", erased
            ).rowcount
        if left:
            marks = ", ".join("?" * len(left))
            conn.execute(
                f"UPDATE pending_file_delete SET attempts = attempts + 1,"
                f" last_try_at = ? WHERE id IN ({marks})",
                (stamp, *left),
            )
    return removed, complete


def _erase_file(job: sqlite3.Row, settled: datetime) -> bool:
    try:
        Path(job["path"]).unlink()
    except FileNotFoundError:
        # У переноса мог закончиться срок ожидания, пока поток ещё работает.
        try:
            created = datetime.fromisoformat(job["created_at"])
        except ValueError:
            log.warning("неизвестная дата задания на стирание %s", job["id"])
            return False
        # Исторические метки SQLite хранят UTC без смещения.
        return (created if created.tzinfo else created.replace(tzinfo=UTC)) < settled
    except OSError:
        log.warning("файл удалённой записи не стёрся, останется в очереди")
        return False
    return True


def _is_child_account(conn: sqlite3.Connection, account_id: int) -> bool:
    row = conn.execute("SELECT role FROM account WHERE id = ?", (account_id,)).fetchone()
    return row is not None and row["role"] == "child"


def last_parent_account(conn: sqlite3.Connection, account_id: int) -> bool:
    """Это единственный оставшийся родительский вход?

    Удалить его — значит закрыть родительский раздел навсегда: заводится
    первая запись только командой на сервере, а без родителя некому завести
    ни детей, ни новые входы.
    """
    row = conn.execute("SELECT role FROM account WHERE id = ?", (account_id,)).fetchone()
    if row is None or row["role"] != "parent":
        return False
    others = conn.execute(
        "SELECT COUNT(*) FROM account WHERE role = 'parent' AND id <> ?", (account_id,)
    ).fetchone()[0]
    return not others
