"""Запросный путь: что нельзя делать в цикле событий.

FastAPI исполняет `async def` прямо в цикле событий, а синхронную ручку уводит
в пул потоков. Значит любой синхронный ввод-вывод внутри `async def` —
распознавание фото, Whisper с ожиданием до трёх минут, копирование на CIFS,
разбор двухсотмегабайтного PDF — останавливает ВСЕ запросы разом: пока
распознаётся фото одного ребёнка, у второго не открывается карточка, а
`/ready` не отвечает монитору и даёт ложный алерт.

Проверка структурная, а не нагрузочная: замерять параллелизм в быстром наборе
дорого и ненадёжно, а правило простое — в роутах приложения `async def` нет.
"""

import inspect

from app.web import auth, routes_child, routes_parent, routes_tutor


def test_no_route_handler_runs_in_the_event_loop():
    offenders = [
        f"{module.__name__}.{route.endpoint.__name__}"
        for module in (auth, routes_child, routes_parent, routes_tutor)
        for route in module.router.routes
        if inspect.iscoroutinefunction(route.endpoint)
    ]

    assert not offenders, (
        "асинхронная ручка блокирует весь сервис на первом же синхронном"
        " вводе-выводе: " + ", ".join(offenders)
    )


def test_uploads_are_staged_next_to_the_database_not_on_the_share():
    """Оригинал при настройке по умолчанию живёт секунды.

    Писать его по CIFS только затем, чтобы через мгновение удалить, — две
    сетевые операции впустую в запросном пути ребёнка.
    """
    source = inspect.getsource(routes_tutor._read_upload)

    assert "db_path.parent" in source
    assert "files_root" in source and "keep_original" in source
