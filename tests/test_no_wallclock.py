import re
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
# `time.time()` — тоже чтение календаря: на нём считается срок родительской
# сессии, и без запрета этот срок невозможно проверить инъекцией времени.
# `time.monotonic()` под запрет не попадает: это не календарь, а секундомер.
FORBIDDEN = re.compile(r"date\.today\(\)|datetime\.now\(|datetime\.utcnow\(|time\.time\(")
# То же самое, но руками SQLite. `datetime('now')` в очереди стирания читал
# настоящие часы в обход `app/clock.py` и мимо проверки выше: та ищет вызовы
# Python. Метка получалась неподменяемой и вдобавок в чужом формате —
# `YYYY-MM-DD HH:MM:SS` вместо ISO с зоной, как во всей остальной базе.
# Исторические `DEFAULT` в миграциях сюда не попадают: каталог `migrations/`
# лежит вне `app/`, а применённый файл не редактируется.
# `DEFAULT CURRENT_TIMESTAMP` под запрет не попадает: это устройство колонки,
# такое же, как в миграциях, а не чтение часов в работающем коде.
FORBIDDEN_SQL = re.compile(
    r"datetime\(\s*'now'|date\(\s*'now'"
    r"|(?<!DEFAULT )CURRENT_TIMESTAMP|(?<!DEFAULT )CURRENT_DATE"
)


def test_no_direct_clock_reads_outside_clock_module():
    offenders = []
    for path in APP.rglob("*.py"):
        if path.name == "clock.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if FORBIDDEN.search(line):
                offenders.append(f"{path.relative_to(APP)}:{number}")

    assert not offenders, (
        "прямое чтение системных часов — тесты станут зависеть от календаря: "
        + ", ".join(offenders)
    )


def test_no_clock_reads_inside_sql():
    """Часы SQLite — те же часы. Их прежде не видел никто.

    `datetime('now')` в очереди стирания выставлял метки настоящим временем в
    обход `app/clock.py`: подменить их в тесте было нечем, а формат расходился
    с ISO, которым записано всё остальное.
    """
    offenders = []
    for path in APP.rglob("*.py"):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if FORBIDDEN_SQL.search(line):
                offenders.append(f"{path.relative_to(APP)}:{number}")

    assert not offenders, (
        "часы читает SQL — момент должен приходить аргументом, как везде: "
        + ", ".join(offenders)
    )
