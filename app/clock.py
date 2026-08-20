from datetime import UTC, datetime


def now(tz=UTC) -> datetime:
    """Единственная точка чтения системных часов.

    Всё остальное принимает дату и время аргументом — иначе тесты начинают
    зависеть от календаря и краснеют через раз.
    """
    return datetime.now(tz)
