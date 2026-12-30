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

from app.web import routes_tutor
from tests.conftest import api_routes


def test_no_route_handler_runs_in_the_event_loop(shared_app):
    routes = list(api_routes(shared_app.routes))
    assert {"/health", "/ready", "/parent/", "/login"} <= {route.path for route in routes}
    offenders = [
        route.path for route in routes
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
    assert "db_path.parent" in inspect.getsource(routes_tutor._read_upload)
    # На шару оригинал переезжает отдельным шагом и только после того, как
    # задача заведена: до этого весь пакет лежит в staging на локальном диске,
    # и ошибка на втором файле не оставляет первый на шаре без строки.
    settling = inspect.getsource(routes_tutor._Piece.settle)
    assert "files_root" in settling and "keep_original" in settling
