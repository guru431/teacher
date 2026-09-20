"""Что из учебных функций сейчас работает — по итогам НАСТОЯЩИХ операций.

`/ready` проверяет базу, схему, каталог файлов и копии. Всё это может быть в
порядке, а главное учебное действие — не работать: модель на `storage-host` не
отвечает, Whisper лежит, каталог учебников недоступен. Экран «Система» при
этом выглядел исправным, и родителю оставалось выводить состояние функций из
инфраструктурных проверок.

Состояние берётся из того, что сервис делал сам, а не из опроса по расписанию:
инференс на каждый анонимный `/ready` стоил бы секунд и грузил бы модель без
повода. Отсюда и третье состояние: «не проверялось» — это не «работает».

Наружу уходят только имя функции, исход и время. Ни ключей, ни адресов, ни
текста ошибки: экран открыт родителю, а не администратору.
"""

import sqlite3
from datetime import datetime

# Порядок — как на экране: от главного учебного действия к вспомогательным.
FEATURES = (
    ("hints", "Подсказки", "разбор задачи с помощником"),
    ("photo", "Фото", "чтение снимка задачи"),
    ("voice", "Голос", "распознавание записи"),
    ("catalogue", "Книги", "поиск файла учебника в каталоге"),
)
# Какая роль модели к какой функции относится. `solver` идёт к подсказкам: без
# эталона не работает ни сверка, ни исход «решено».
BY_ROLE = {
    "dialog": "hints",
    "solver": "hints",
    "practice": "hints",
    "quiz": "hints",
    "vision": "photo",
}


def note(
    conn: sqlite3.Connection, feature: str, *, ok: bool, moment: datetime
) -> None:
    """Запомнить исход настоящей операции. Тихо: это наблюдение, а не работа.

    Ошибки записи глотаются намеренно — в том числе «нет такой таблицы» на
    старой схеме. Учебное действие не должно падать из-за того, что не удалось
    записать наблюдение о нём.

    **Коммитит сразу, поэтому звать только тогда, когда незавершённой записи на
    этом соединении нет.** Наблюдение должно доживать до экрана «Система» даже
    если само действие потом откатится — иначе о молчащей модели узнать неоткуда.
    Обратная сторона: вызов внутри чужой транзакции фиксирует её досрочно. Такой
    вызов в проекте был один — `make_practice` звал модель между вставками, — и
    он переписан так, чтобы сетевые вызовы шли до транзакции, а не внутри неё.
    """
    if feature not in {key for key, _, _ in FEATURES}:
        return
    try:
        conn.execute(
            "INSERT INTO feature_state (name, ok, checked_at) VALUES (?, ?, ?)"
            " ON CONFLICT (name) DO UPDATE SET ok = excluded.ok,"
            " checked_at = excluded.checked_at",
            (feature, int(ok), moment.isoformat()),
        )
        conn.commit()
    except sqlite3.Error:  # pragma: no cover — защита от старой схемы
        pass


def note_role(
    conn: sqlite3.Connection, role: str, *, ok: bool, moment: datetime
) -> None:
    """То же, но по роли модели: вызывающему незачем знать карту функций."""
    feature = BY_ROLE.get(role)
    if feature is not None:
        note(conn, feature, ok=ok, moment=moment)


def states(conn: sqlite3.Connection) -> list[dict]:
    """Состояние каждой функции для экрана «Система».

    «Не проверялось» — отдельный исход, а не «работает»: свежий сервис, где
    подсказку ещё ни разу не просили, ничего о себе не знает, и говорить
    родителю «всё в порядке» было бы обещанием без основания.
    """
    try:
        known = {
            row["name"]: row
            for row in conn.execute("SELECT name, ok, checked_at FROM feature_state")
        }
    except sqlite3.Error:  # pragma: no cover — защита от старой схемы
        known = {}
    return [
        {
            "key": key,
            "title": title,
            "what": what,
            "state": "unknown"
            if key not in known
            else ("ok" if known[key]["ok"] else "failed"),
            "at": known[key]["checked_at"] if key in known else None,
        }
        for key, title, what in FEATURES
    ]
