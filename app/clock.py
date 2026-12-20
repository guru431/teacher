"""Часы и календарь. Единственная точка чтения системного времени.

Момент хранится в UTC — `created_at`, `started_at` и прочие метки сравнимы
между собой независимо от того, где стоит сервер. А «сегодня» у семьи местное:
разбор в 00:30 понедельника по Москве в UTC-сутках попадал во вчера и в
прошлую неделю, и карточка, открытая ночью перед школой, показывала «сегодня»
= вчера. Поэтому день считается в зоне семьи (`TEACHER_TZ`), а не в UTC.
"""

import os
from datetime import UTC, date, datetime, tzinfo
from zoneinfo import ZoneInfo

# Зона семьи, а не сервера: сервис домашний, и «сегодня» у него одно на всех.
DEFAULT_TZ = "Europe/Moscow"


def local_tz() -> tzinfo:
    """Зона, в которой считается «сегодня».

    Читается из окружения на каждый вызов, а не кэшируется: `ZoneInfo` кэширует
    сам, а замороженное значение нельзя было бы подменить в тесте. Неизвестное
    имя зоны — это ошибка настройки, и она поднимается, а не подменяется на UTC:
    тихий откат к UTC вернул бы ровно ту ошибку, ради которой зона заведена.
    """
    return ZoneInfo(os.environ.get("TEACHER_TZ") or DEFAULT_TZ)


def now(tz=UTC) -> datetime:
    """Момент времени. По умолчанию UTC — в этом виде он и хранится.

    Всё остальное принимает дату и время аргументом — иначе тесты начинают
    зависеть от календаря и краснеют через раз.
    """
    return datetime.now(tz)


def today() -> date:
    """Сегодняшний день у семьи, а не у сервера."""
    return now(local_tz()).date()


def local_date(moment: datetime) -> date:
    """Местный день этого момента. Момент приходит аргументом — часы не читаются."""
    return _local_moment(moment).date()


def _local_moment(moment: datetime) -> datetime:
    if moment.tzinfo is None:  # pragma: no cover — все метки пишутся с зоной
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(local_tz())


def local_day(stamp: str) -> str:
    """Метка `created_at`/`started_at` (UTC) → местный день `YYYY-MM-DD`.

    Разбором, а не `substr(…, 1, 10)`: срез отдаёт день UTC, и разбор в 00:30
    понедельника по Москве попадал в воскресенье вместе с серией дней и
    недельной целью.
    """
    return local_date(datetime.fromisoformat(stamp)).isoformat()


def local_datetime(stamp: str) -> str:
    return _local_moment(datetime.fromisoformat(stamp)).strftime("%Y-%m-%d %H:%M")


def day_starts_at(day: date) -> str:
    """Начало местных суток как метка UTC — граница для сравнения `>= ?`.

    «Местный день не раньше понедельника» — это «момент не раньше местной
    полуночи понедельника», и в таком виде условие ложится на индекс, а не
    заставляет пересчитывать зону для каждой строки.
    """
    return datetime.combine(day, datetime.min.time(), tzinfo=local_tz()).astimezone(UTC).isoformat()


def epoch() -> float:
    """Секунды с эпохи — для сроков, которые считаются в числах, а не в датах.

    Отдельная функция, а не `time.time()` по месту: срок родительской сессии
    иначе невозможно проверить инъекцией времени, и запрет на прямое чтение
    часов пришлось бы объявлять шире, чем он проверяется.
    """
    return now().timestamp()
