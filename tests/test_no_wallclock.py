import re
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
FORBIDDEN = re.compile(r"date\.today\(\)|datetime\.now\(|datetime\.utcnow\(")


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
