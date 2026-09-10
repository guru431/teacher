"""Числа в детском ответе и в реплике модели: что считать одним и тем же числом.

Один модуль на двоих — на стража (`guard`) и на сверку ответа (`store`), —
потому что расхождение здесь стоит дорого в обе стороны: страж, не узнавший
«пятнадцать» при эталоне «15», пропускает готовый ответ на экран, а сверка, не
узнавшая «0,67» при эталоне «2/3», объявляет верное решение ошибкой. Раньше
страж сравнивал числа как строки («0.50» ≠ «0.5»), а сверка брала из ответа
только последнее число — «2/3» проверялось по тройке, а «x=2, y=3» не
проверялось вовсе.

Разбор нарочно школьный, а не общематематический: десятичные с запятой и
точкой, обыкновенные дроби `a/b`, проценты, числительные до ста и «половина —
треть — четверть — полтора». Единицы измерения («150 см» против «1,5 м») сюда
не входят: перевод величин — это отдельная система, и в спецификации она
помечена как задуманная, а не готовая.
"""

import re

# Одно число: знак, цифры, дробная часть через запятую или точку.
_NUMBER = re.compile(r"-?\d+(?:[.,]\d+)?")
# Обыкновенная дробь: «2/3», «-1/2». Пробелы вокруг косой черты школьник ставит.
_FRACTION = re.compile(r"(-?\d+(?:[.,]\d+)?)\s*/\s*(\d+(?:[.,]\d+)?)")
# Процент сразу за числом — и знаком, и словом в любом падеже.
_PERCENT = re.compile(r"^\s*(?:%|процент\w*)", re.IGNORECASE)

_UNITS = {
    "ноль": 0, "нуль": 0,
    "один": 1, "одна": 1, "одно": 1,
    "два": 2, "две": 2,
    "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8,
    "девять": 9, "десять": 10, "одиннадцать": 11, "двенадцать": 12,
    "тринадцать": 13, "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16,
    "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19,
}
_TENS = {
    "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
    "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80, "девяносто": 90,
    "сто": 100,
}
# Доли, которые школьник пишет словом, а не дробью.
_PARTS = {
    "половина": 0.5, "половины": 0.5, "половину": 0.5, "пол": 0.5,
    "полтора": 1.5, "полторы": 1.5,
    "четверть": 0.25, "четверти": 0.25,
    "треть": 1 / 3, "трети": 1 / 3,
}
NUMERAL_WORDS = frozenset(_UNITS) | frozenset(_TENS) | frozenset(_PARTS)

# Точность округления, дальше которой сравнивать бессмысленно: 2/3 и 0,6667
# различаются на уровне, где школьный ответ уже не пишут.
_EXACT = 1e-9


def _as_float(token: str) -> float:
    return float(token.replace(",", "."))


def _decimals(token: str) -> int:
    """Сколько знаков после запятой написал человек — с такой точностью и сверяем."""
    head, _, tail = token.replace(",", ".").partition(".")
    return len(tail)


def readings(text: str) -> list[tuple[set[float], int]]:
    """Числа текста по порядку: (допустимые прочтения, знаков после запятой).

    Прочтений у одного места может быть несколько: «50 %» — это и 50, и 0,5, и
    какое из двух имел в виду человек, по записи не видно. Поэтому место
    хранит множество, а совпадением считается пересечение.
    """
    found: list[tuple[set[float], int]] = []
    rest = text or ""
    consumed = 0

    while consumed < len(rest):
        fraction = _FRACTION.search(rest, consumed)
        number = _NUMBER.search(rest, consumed)
        if fraction is not None and (number is None or fraction.start() <= number.start()):
            above, below = _as_float(fraction[1]), _as_float(fraction[2])
            if below:
                found.append(({above / below}, 4))
            consumed = fraction.end()
            continue
        if number is None:
            break
        value = _as_float(number.group())
        # Процент читается двояко: «50 %» при эталоне «0,5» — тот же ответ,
        # записанный иначе, а при эталоне «50 %» — он же в лоб.
        tail = rest[number.end() : number.end() + 12]
        seen = {value, value / 100} if _PERCENT.match(tail) else {value}
        found.append((seen, _decimals(number.group())))
        consumed = number.end()

    found.extend((values, 4) for values in _worded(rest))
    return found


def _worded(text: str) -> list[set[float]]:
    """Числа, написанные словами: «двадцать восемь», «полтора», «четверть».

    Соседние числительные складываются — до ста этого достаточно: «двадцать
    восемь» = 20 + 8, «сто» = 100. Любое другое слово закрывает число.
    """
    values: list[set[float]] = []
    running: float | None = None
    for word in re.split(r"[^\w-]+", (text or "").casefold()):
        if word in _PARTS:
            if running is not None:
                values.append({running})
                running = None
            values.append({_PARTS[word]})
            continue
        piece = _UNITS.get(word, _TENS.get(word))
        if piece is None:
            if running is not None:
                values.append({running})
                running = None
            continue
        running = piece if running is None else running + piece
    if running is not None:
        values.append({running})
    return values


def _match(mine: tuple[set[float], int], theirs: tuple[set[float], int]) -> bool:
    """Два места — про одно и то же число?

    Точное совпадение либо совпадение с точностью, с которой ответ написан:
    ребёнок, ответивший «0,67» на эталон «2/3», решил задачу, а не ошибся.
    Целое сравнивается только точно — иначе «15» сходилось бы с «14,6».
    """
    digits = min(mine[1], theirs[1])
    for value in mine[0]:
        for other in theirs[0]:
            if abs(value - other) < _EXACT:
                return True
            if digits and round(value, digits) == round(other, digits):
                return True
    return False


def values_of(text: str) -> list[set[float]]:
    """Только прочтения, без точности — стражу большего не нужно."""
    return [seen for seen, _ in readings(text)]


def share_a_number(text: str, other: str) -> bool:
    """Хоть одно число из `other` встречается в `text`. Это и ищет страж."""
    mine = readings(text)
    return any(_match(place, expected) for expected in readings(other) for place in mine)


def same_answer(given: str, expected: str) -> bool | None:
    """Ответ ребёнка сходится с эталоном? `None` — запись не разобрана.

    Сравниваются все числа, а не последнее: у эталона «15 яблок и 3 груши» их
    два, и ответ «15» — это половина решения, а не решение. Порядок не важен —
    «x=2, y=3» и «y=3, x=2» одно и то же, — а вот количество важно.

    `None` вместо «неверно», когда сверять нечем: эталон числовой, а в ответе
    чисел нет вовсе. «Неверно» на «не знаю» — это неправда о работе ребёнка.
    """
    mine, theirs = readings(given), readings(expected)
    if not theirs:
        return _words(given) == _words(expected)
    if not mine:
        return None

    if len(mine) != len(theirs):
        return False
    unused = list(mine)
    for place in theirs:
        found = next((other for other in unused if _match(other, place)), None)
        if found is None:
            return False
        unused.remove(found)
    return True


def _words(text: str) -> list[str]:
    """Слова ответа без регистра и знаков — «Подлежащее» и «подлежащее» едины."""
    return [word for word in re.split(r"[^\w-]+", (text or "").casefold()) if word]
