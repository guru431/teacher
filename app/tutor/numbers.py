"""Числа в детском ответе и в реплике модели: что считать одним и тем же числом.

Один модуль на двоих — на стража (`guard`) и на сверку ответа (`store`), —
потому что расхождение здесь стоит дорого в обе стороны: страж, не узнавший
«пятнадцать» при эталоне «15», пропускает готовый ответ на экран, а сверка, не
узнавшая «0,67» при эталоне «2/3», объявляет верное решение ошибкой. Раньше
страж сравнивал числа как строки («0.50» ≠ «0.5»), а сверка брала из ответа
только последнее число — «2/3» проверялось по тройке, а «x=2, y=3» не
проверялось вовсе.

Разбор нарочно школьный, а не общематематический: десятичные с запятой и
точкой, обыкновенные дроби `a/b`, проценты, числительные до 999 999 и «половина —
треть — четверть — полтора», в том числе с числителем: «две трети».

У числа, кроме значения, есть ещё три свойства, и без них сверка засчитывала
математически разные ответы (аудит 2026-09-13):

* **Точность приблизительная или точная.** Допуск округления нужен ровно там,
  где эталон сам не записывается конечной дробью: «0,67» при эталоне «2/3» —
  решённая задача. Между двумя точно записанными числами допуска нет вовсе,
  иначе «0,1» сходилось с «0,14» — по общему числу знаков, которое выбирал сам
  отвечающий.
* **Единица измерения.** «15 см» и «15 м» — разные ответы. Перевода величин
  здесь по-прежнему нет (это отдельная система), но явно несовместимые единицы
  больше не объявляются одним ответом. Единицу, не названную ребёнком, сверка
  прощает: эталон «15 см» засчитывает и «15».
* **Обозначение величины.** «x=3, y=2» и «x=2, y=3» — разные ответы, хотя
  множество чисел у них одно. Если обозначения есть с обеих сторон, они
  обязаны совпасть.
* **Предмет счёта** — но только там, где чисел несколько. «15 груш и 3 яблока»
  и «15 яблок и 3 груши» различаются ровно им, а при одном числе он ничего не
  уточняет и лишь грозит объявить неверным правильный ответ, названный другим
  словом. Сравниваются основы: падеж у предмета свой в каждом ответе.

Знак читается и словом: «минус пять» — это −5. Прежде словесная ветка строила
голое значение без знака, единицы и предмета, и «минус пять» сходилось с «5».

Процент читается однозначно: «50 %» — это 0,5. Прежде он имел сразу два
значения (50 и 0,5), и «50 %» сходилось с «50».
"""

import re
from dataclasses import dataclass

# Одно число: знак, цифры, дробная часть через запятую или точку. Дефис сразу
# за цифрой — не знак, а вычитание, диапазон или дата: «20-15» читалось как 20
# и −15, хотя та же запись с пробелами («20 - 15») давала 20 и 15, и страж не
# узнавал эталон «15» в «20-15».
# Цифра в имени величины («x1=2») не образует отдельного числа.
_SCALAR_START = r"(?:(?<!\d)-|(?<!\w))"
_NUMBER = re.compile(_SCALAR_START + r"\d+(?:[.,]\d+)?")
# Обыкновенная дробь: «2/3», «-1/2». Пробелы вокруг косой черты школьник ставит.
_FRACTION = re.compile(
    r"(?:(?P<whole>" + _SCALAR_START + r"\d+)[ \t]+)?"
    r"(?P<numerator>" + _SCALAR_START + r"\d+(?:[.,]\d+)?)\s*/\s*"
    r"(?P<denominator>\d+(?:[.,]\d+)?)"
)
# Процент сразу за числом — и знаком, и словом в любом падеже.
_PERCENT = re.compile(r"^\s*(?:%|процент(?:а|ов|ы)?\b)", re.IGNORECASE)
# Обозначение величины перед числом: «x = 3», «S=12».
_LABEL_NAME = r"[а-яёa-z]\w{0,11}"
_LABEL = re.compile(r"(?<!\w)(" + _LABEL_NAME + r")\s*=\s*$", re.IGNORECASE)
_VARIABLES = str.maketrans("хуасрое", "xyacpoe")

_UNITS_NUMERALS = {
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
}
_HUNDREDS = dict(zip(
    ("сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот",
     "семьсот", "восемьсот", "девятьсот"), range(100, 1000, 100)
))
_THOUSANDS = frozenset(("тысяча", "тысячи", "тысяч"))
# Доли, которые школьник пишет словом, а не дробью. Второе значение — точная ли
# это запись: «треть» не записывается конечной дробью, «четверть» записывается.
_PARTS = {
    "половина": (0.5, True), "половины": (0.5, True), "половину": (0.5, True),
    "полтора": (1.5, True), "полторы": (1.5, True),
    "четверть": (0.25, True), "четверти": (0.25, True),
    "треть": (1 / 3, False), "трети": (1 / 3, False),
}
for _denominator, _ordinal in {
    2: "втор", 3: "треть", 4: "четвёрт", 5: "пят", 6: "шест",
    7: "седьм", 8: "восьм", 9: "девят", 10: "десят", 11: "одиннадцат",
    12: "двенадцат", 13: "тринадцат", 14: "четырнадцат", 15: "пятнадцат",
    16: "шестнадцат", 17: "семнадцат", 18: "восемнадцат", 19: "девятнадцат",
    20: "двадцат", 100: "сот", 1000: "тысячн",
}.items():
    endings = ("я", "их") if _denominator == 3 else ("ая", "ых")
    for ending in endings:
        _PARTS[_ordinal.replace("ё", "е") + ending] = (
            1 / _denominator, _denominator in {2, 4, 5, 8, 10, 20, 100, 1000},
        )
_COUNT_SCALES = dict.fromkeys(("десяток", "десятка", "десятков", "десятки"), 10)
_COUNT_SCALES.update(dict.fromkeys(("сотня", "сотни", "сотен", "сотню"), 100))
NUMERAL_WORDS = (frozenset(_UNITS_NUMERALS) | frozenset(_TENS) | frozenset(_PARTS)
                 | frozenset(_HUNDREDS) | _THOUSANDS | _COUNT_SCALES.keys())


def _cardinal(words: list[str]) -> int | None:
    """Целое числительное целиком; неверный порядок не превращается в сумму."""
    if not words:
        return 0
    scales = [i for i, word in enumerate(words) if word in _THOUSANDS]
    if scales:
        if len(scales) != 1:
            return None
        at = scales[0]
        high = _cardinal(words[:at]) if at else 1
        low = _cardinal(words[at + 1:])
        if high is None or low is None or not 1 <= high <= 999 or low > 999:
            return None
        return high * 1000 + low
    rest = list(words)
    total = _HUNDREDS.get(rest[0], 0)
    if total:
        rest.pop(0)
    if rest and rest[0] in _TENS:
        total += _TENS[rest.pop(0)]
        if rest and _UNITS_NUMERALS.get(rest[0], 100) < 10:
            total += _UNITS_NUMERALS[rest.pop(0)]
    elif rest and rest[0] in _UNITS_NUMERALS:
        total += _UNITS_NUMERALS[rest.pop(0)]
    return None if rest else total

# Единицы, которые школьник пишет после числа. Список закрытый и намеренно
# короткий: обычное существительное («яблок», «груши») единицей не считается —
# иначе «15 яблок» и «яблок 15» стали бы разными ответами. Значение — та
# величина, к которой единица относится; сравниваются именно записи, перевода
# между ними нет.
_MEASURES = {
    "мм": "мм", "см": "см", "дм": "дм", "м": "м", "км": "км",
    "мг": "мг", "г": "г", "кг": "кг", "ц": "ц", "т": "т",
    "мл": "мл", "л": "л",
    "с": "с", "сек": "с", "секунд": "с", "секунды": "с", "секунда": "с",
    "мин": "мин", "минут": "мин", "минуты": "мин", "минута": "мин",
    "ч": "ч", "час": "ч", "часа": "ч", "часов": "ч",
    "сут": "сут", "суток": "сут", "сутки": "сут",
    "руб": "руб", "р": "руб", "₽": "руб", "рубль": "руб", "рубля": "руб",
    "рублей": "руб", "коп": "коп", "копеек": "коп",
    "%": "%",
}
for _unit, _names in {
    "мм": "миллиметр миллиметра миллиметров миллиметры",
    "см": "сантиметр сантиметра сантиметров сантиметры",
    "дм": "дециметр дециметра дециметров дециметры",
    "м": "метр метра метров метры",
    "км": "километр километра километров километры",
    "мг": "миллиграмм миллиграмма миллиграммов миллиграммы",
    "г": "грамм грамма граммов граммы",
    "кг": "килограмм килограмма килограммов килограммы",
    "ц": "центнер центнера центнеров центнеры",
    "т": "тонна тонны тонн",
    "мл": "миллилитр миллилитра миллилитров миллилитры",
    "л": "литр литра литров литры",
}.items():
    _MEASURES.update(dict.fromkeys(_names.split(), _unit))
_RATES = {
    ("км", "ч"): "км/ч",
    ("м", "с"): "м/с",
    ("км", "мин"): "км/мин",
    ("м", "мин"): "м/мин",
}
# Единица сразу за числом: знак процента, градус или слово из списка.
_UNIT_AFTER = re.compile(
    r"^\s*(%|°|[а-яёa-z]+[²³]?\b)(?:\s*/\s*([а-яёa-z]+)\b)?", re.IGNORECASE
)
# Предмет счёта сразу за числом: «15 яблок». Единицей он не считается (см.
# `_MEASURES`), но два числа друг от друга отличает только он.
_NOUN_AFTER = re.compile(r"^\s*([A-Za-zА-Яа-яЁё]{3,})\b", re.UNICODE)
# «минус» словом перед числом — хоть перед цифрой, хоть перед числительным.
_MINUS_BEFORE = re.compile(r"(?<!\w)минус\s*$", re.IGNORECASE | re.UNICODE)
# Слово или отдельный знак: так видно, что стоит прямо перед «минус».
_TOKEN = re.compile(r"[\w-]+|[^\w\s]", re.UNICODE)
# Сколько знаков основы сравнивать у предмета счёта. Склонение меняет хвост
# («яблоко», «яблока», «яблок»), а начало слова — нет.
_STEM = 4

# Точность округления, дальше которой сравнивать бессмысленно: 2/3 и 0,6667
# различаются на уровне, где школьный ответ уже не пишут.
_EXACT = 1e-9


@dataclass(frozen=True)
class Reading:
    """Одно место с числом: что там написано и чем это число обставлено."""

    values: frozenset[float]
    digits: int
    """Сколько знаков после запятой написал человек."""

    exact: bool
    """Запись точная (целое, конечная дробь) или приблизительная (2/3, треть)."""

    unit: str | None = None
    label: str | None = None

    noun: str | None = None
    """Основа предмета счёта: «15 яблок» → «ябло». Считается только при
    нескольких числах — см. `same_answer`."""


def _as_float(token: str) -> float:
    return float(token.replace(",", "."))


def _decimals(token: str) -> int:
    """Сколько знаков после запятой написал человек — с такой точностью и сверяем."""
    _, _, tail = token.replace(",", ".").partition(".")
    return len(tail)


def _notation(text: str) -> str:
    """Привести типографские и простые LaTeX-записи к школьным."""
    source = (text or "").replace("−", "-").replace("ё", "е").replace("Ё", "Е")
    source = re.sub(r"[–—](?=\d)", "-", source)
    source = re.sub(
        r"(?<![\w.,])\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?!\d|[ \t]*/)",
        lambda match: re.sub(r"[ \u00a0\u202f]", "", match.group()), source,
    )
    source = source.replace("\u00a0", " ").replace("\u202f", " ")
    source = re.sub(
        r"\\(?:d|t)?frac\s*\{(-?\d+)\}\s*\{(\d+)\}", r"\1/\2", source,
    )
    return source.replace(r"\%", "%").replace(r"\(", "").replace(r"\)", "").replace("$", "")


def _unit_after(tail: str) -> str | None:
    """Единица измерения сразу за числом. Обычное существительное — не единица."""
    found = _UNIT_AFTER.match(tail)
    if found is None:
        return None
    word = found[1]
    base = _MEASURES.get(word.casefold())
    if found[2]:
        return _RATES.get((base, _MEASURES.get(found[2].casefold())))
    if word.casefold() == "с" and re.match(r"[ \t]+[а-яёa-z]", tail[found.end():], re.IGNORECASE):
        return None  # «15 с остатком» — предлог, а не секунды.
    if word.endswith(("²", "³")):
        base = _MEASURES.get(word[:-1].casefold())
        return f"{base}{word[-1]}" if base else None
    if word == "°":
        return "°"
    return base


def _noun_after(tail: str) -> str | None:
    """Предмет счёта сразу за числом: «15 яблок» → основа «ябло».

    Сравниваются основы, а не слова: падеж у предмета свой в каждом ответе
    («яблоко», «яблока», «яблок»), и требовать точного совпадения значило бы
    объявлять неверным правильный ответ из-за грамматики. Единицы измерения и
    сами числительные предметом счёта не считаются — у них своя роль.
    """
    found = _NOUN_AFTER.match(tail)
    if found is None:
        return None
    word = found[1].casefold()
    if word in _MEASURES or word in NUMERAL_WORDS:
        return None
    return word[:_STEM]


def _label_before(text: str, position: int) -> str | None:
    """Обозначение величины слева от числа: «x = 3» → «x»."""
    prefix = re.sub(r"\bминус\s*$", "", text[:position], flags=re.IGNORECASE)
    found = _LABEL.search(prefix)
    if found is None:
        return None
    label = found[1].casefold()
    if label in {"ответ", "результат", "итог"}:
        return None
    if len(label) == 1 or label[1:].isdigit():
        return label[0].translate(_VARIABLES) + label[1:]
    return label


def _negated_before(text: str, position: int) -> bool:
    """Перед числом стоит слово «минус»? «минус пять» — это −5, а не 5.

    Между двумя числами «минус» — вычитание, а не знак: «20 минус 15» — это 20
    и 15, как и «20 - 15» (см. `_SIGN`). Прежде слово было знаком всегда, и
    страж не узнавал эталон «15» в той записи, которую дефисом узнавал.
    """
    found = _MINUS_BEFORE.search(text[:position])
    return found is not None and not _after_a_number(text, found.start())


def _after_a_number(text: str, position: int) -> bool:
    """Прямо перед позицией — число, хоть с единицей: «20», «20 см», «двадцать»."""
    tokens = _TOKEN.findall(text[max(position - 40, 0) : position])
    if tokens and tokens[-1].casefold() in _MEASURES:
        tokens.pop()
    if not tokens:
        return False
    return tokens[-1][-1].isdigit() or tokens[-1].casefold() in NUMERAL_WORDS


def _attributes(source: str, position: int) -> tuple[str | None, str | None]:
    """(единица, предмет счёта) сразу за числом. Единица главнее предмета."""
    tail = source[position:]
    unit = _unit_after(tail)
    return unit, (None if unit else _noun_after(tail))


def readings(text: str) -> list[Reading]:
    """Числа текста по порядку, вместе с точностью, единицей и обозначением."""
    found: list[Reading] = []
    rest = _notation(text)
    consumed = 0

    while consumed < len(rest):
        fraction = _FRACTION.search(rest, consumed)
        number = _NUMBER.search(rest, consumed)
        # «5/0» — не дробь, но и не пустое место: такая запись читается как два
        # отдельных числа. Прежде она проглатывалась целиком вместе с числителем.
        if (
            fraction is not None
            and _as_float(fraction["denominator"])
            and (number is None or fraction.start() <= number.start())
        ):
            value = _as_float(fraction["numerator"]) / _as_float(fraction["denominator"])
            if whole := fraction["whole"]:
                value = (-1 if whole.startswith("-") else 1) * (abs(_as_float(whole)) + abs(value))
            if value > 0 and _negated_before(rest, fraction.start()):
                value = -value
            # Дробь точна, когда делится нацело либо конечной дробью:
            # «4/2» — это 2, а «2/3» записать конечной дробью нельзя.
            unit, noun = _attributes(rest, fraction.end())
            if _PERCENT.match(rest[fraction.end():]):
                value, unit, noun = value / 100, "%", None
            exact = abs(round(value, 6) - value) < _EXACT
            found.append(
                Reading(
                    values=frozenset({value}),
                    digits=6 if exact else 4,
                    exact=exact,
                    unit=unit,
                    label=_label_before(rest, fraction.start()),
                    noun=noun,
                )
            )
            consumed = fraction.end()
            continue
        if number is None:
            break

        value = _as_float(number.group())
        # «минус 5» и «−5» — одно и то же число: словесный знак читается так же,
        # как знак-символ, иначе он просто терялся.
        if value > 0 and _negated_before(rest, number.start()):
            value = -value
        unit, noun = _attributes(rest, number.end())
        # Процент читается однозначно: «50 %» — это 0,5. Двойное прочтение
        # (50 и 0,5) объявляло «50 %» и «50» одним и тем же ответом.
        if _PERCENT.match(rest[number.end() : number.end() + 12]):
            value, unit, noun = value / 100, "%", None
        found.append(
            Reading(
                values=frozenset({value}),
                digits=_decimals(number.group()) + (2 if unit == "%" else 0),
                exact=True,
                unit=unit,
                label=_label_before(rest, number.start()),
                noun=noun,
            )
        )
        consumed = number.end()

    found.extend(_worded(rest))
    return found


def _worded(text: str) -> list[Reading]:
    """Числа, написанные словами: «двадцать восемь», «минус пять», «полтора».

    Соседние числительные разбираются одной записью до 999 999 с проверкой
    порядка сотен, десятков и тысяч. Другое слово закрывает число.

    Знак и то, что стоит за числом, читаются наравне с цифровой записью.
    Прежде словесная ветка строила голое значение без знака, единицы и предмета,
    и сверка объявляла одним ответом «минус пять» и «5», «пять см» и «5 м».
    """
    source = text or ""
    found: list[Reading] = []
    running: float | None = None
    words: list[str] = []
    running_start = 0
    running_end = 0
    negative = False
    minus_end = 0

    def place(amount: float, position: int, *, start: int, digits: int, exact: bool) -> None:
        unit, noun = _attributes(source, position)
        if _PERCENT.match(source[position:position + 12]):
            amount, unit, noun, digits = amount / 100, "%", None, digits + 2
        found.append(
            Reading(
                values=frozenset({amount}),
                digits=digits,
                exact=exact,
                unit=unit,
                label=_label_before(source, start),
                noun=noun,
            )
        )

    def flush() -> None:
        nonlocal running, negative
        if running is not None and _cardinal(words) is not None:
            place(-running if negative else running, running_end, start=running_start, digits=0, exact=True)
        running = None
        words.clear()
        negative = False

    for match in re.finditer(r"[\w-]+", source, re.UNICODE):
        word = match.group().casefold()
        # «минус» — знак только числа сразу за ним, как и в цифровой ветке
        # (`_MINUS_BEFORE`): «минус. Пять» — конец фразы и новое число 5.
        if negative and running is None and source[minus_end : match.start()].strip():
            negative = False
        if word == "минус":
            flush()
            # Между двумя числами — вычитание, а не знак (`_negated_before`).
            negative = not _after_a_number(source, match.start())
            minus_end = match.end()
            continue
        if word in _PARTS:
            amount, exact = _PARTS[word]
            start = running_start if running is not None else match.start()
            # «две трети», «три четверти»: числительное перед долей — её
            # числитель, а не отдельное число. Прежде «две» уходило числом 2, и
            # «две трети» сходились с «2 и 1/3», а не с «2/3». У «полтора»
            # числителя не бывает.
            if running is not None and amount < 1 and _cardinal(words) is not None:
                amount, running = running * amount, None
            signed = negative
            flush()
            place(-amount if signed else amount, match.end(), start=start, digits=4, exact=exact)
            continue
        if word in _COUNT_SCALES:
            amount = (running if running is not None else 1) * _COUNT_SCALES[word]
            start = running_start if running is not None else match.start()
            signed = negative
            valid = _cardinal(words) is not None
            running = None
            flush()
            if valid:
                place(-amount if signed else amount, match.end(), start=start, digits=0, exact=True)
            continue
        # «пол-литра», «пол-яблока»: половина того, что за дефисом. Одно «пол»
        # числом не считается — это чаще пол комнаты, чем половина.
        if word.startswith("пол-"):
            signed = negative
            flush()
            place(-0.5 if signed else 0.5, match.start() + 4, start=match.start(), digits=4, exact=True)
            continue
        if word not in NUMERAL_WORDS:
            flush()
            continue
        if running is not None and source[running_end:match.start()].strip():
            flush()
        if running is None:
            running_start = match.start()
        words.append(word)
        running = _cardinal(words)
        # Невалидная последовательность сохраняется до конца, а не начинает
        # новый разбор со следующего слова.
        if running is None:
            running = 0
        running_end = match.end()
    flush()
    return found


def _match(mine: Reading, theirs: Reading, *, with_noun: bool = False, with_label: bool = True) -> bool:
    """Два места — про одно и то же число?

    Точное совпадение либо — когда хотя бы одна запись приблизительная —
    совпадение с точностью, с которой записано менее точное из двух: ребёнок,
    ответивший «0,67» на эталон «2/3», решил задачу, а не ошибся. Между двумя
    точными записями допуска нет: «0,1» и «0,14» — разные ответы.

    Несовпадающие единицы («15 см» против «15 м») разводят числа, даже если
    сами значения равны. Единица, не названная одной из сторон, не мешает:
    ребёнок сплошь и рядом пишет голое число.
    """
    if mine.unit and theirs.unit and mine.unit != theirs.unit:
        return False
    if with_label and mine.label and theirs.label and mine.label != theirs.label:
        return False
    if with_noun and mine.noun and theirs.noun and mine.noun != theirs.noun:
        return False

    digits = min(mine.digits, theirs.digits)
    approximate = not (mine.exact and theirs.exact)
    for value in mine.values:
        for other in theirs.values:
            if abs(value - other) < _EXACT:
                return True
            if approximate and digits and round(value, digits) == round(other, digits):
                return True
    return False


def share_a_number(text: str, other: str) -> bool:
    """Хоть одно число из `other` встречается в `text`. Это и ищет страж."""
    mine = readings(text)
    return any(
        _match(place, expected, with_label=False)
        for expected in readings(other) for place in mine
    )


def same_answer(given: str, expected: str) -> bool | None:
    """Ответ ребёнка сходится с эталоном? `None` — запись не разобрана.

    Сравниваются все числа, а не последнее: у эталона «15 яблок и 3 груши» их
    два, и ответ «15» — это половина решения, а не решение. Порядок не важен —
    «2 и 3» и «3 и 2» одно и то же, — а вот количество важно. Если же величины
    названы с обеих сторон («x=2, y=3»), сходиться обязаны и обозначения: набор
    чисел у «x=3, y=2» тот же самый, а ответ другой.

    `None` вместо «неверно», когда сверять нечем: эталон числовой, а в ответе
    чисел нет вовсе. «Неверно» на «не знаю» — это неправда о работе ребёнка.

    Ответ словами сверяется так же, как числовой, — без порядка: «Ока, Волга»
    при эталоне «Волга, Ока» — тот же ответ. Сравниваются наборы с повторами, а
    не множества: лишнее или пропущенное слово по-прежнему расхождение.
    """
    if not _supported_answer(given) or not _supported_answer(expected):
        return None
    mine, theirs = readings(given), readings(expected)
    if not theirs:
        return sorted(_words(given)) == sorted(_words(expected))
    if not mine:
        return None

    if len(mine) != len(theirs):
        return False
    # Предмет счёта различает числа только там, где их несколько: «15 груш и 3
    # яблока» и «15 яблок и 3 груши» — один и тот же набор чисел и разные
    # ответы. При одном числе он не уточняет ничего, а отвергнуть верное «15»
    # из-за того, что ребёнок назвал предмет не тем словом, что учебник, легко.
    by_noun = len(theirs) > 1
    options = [
        [index for index, other in enumerate(mine) if _match(other, place, with_noun=by_noun)]
        for place in theirs
    ]
    # У записи без единицы может быть несколько пар. При необходимости
    # переносим её на другую пару, чтобы сохранить совпадение с явной единицей.
    assigned: dict[int, int] = {}

    def assign(expected_index: int, seen: set[int]) -> bool:
        for index in options[expected_index]:
            if index in seen:
                continue
            seen.add(index)
            if index not in assigned or assign(assigned[index], seen):
                assigned[index] = expected_index
                return True
        return False

    return all(assign(index, set()) for index in range(len(theirs)))


def _words(text: str) -> list[str]:
    """Слова ответа без регистра и знаков — «Подлежащее» и «подлежащее» едины."""
    return [word for word in re.split(r"[^\w-]+", (text or "").casefold().replace("ё", "е")) if word]


def _supported_answer(text: str) -> bool:
    """Короткий ответ: скаляры с единицами/именами или список таких скаляров.

    Выражения, отношения, отрицание и частичный разбор не сверяем. Извлечение
    чисел из произвольной реплики остаётся только у стража.
    """
    source = _notation(text).casefold().strip()
    if source.rstrip(".!") == "нет":
        return True
    if re.search(r"\b(?:не|нет|кроме|миллион\w*|миллиард\w*)\b", source):
        return False
    if not readings(source):
        return any(char.isalpha() for char in source) and not re.search(r"[\d<>=+*/^{}()[\]²³]", source)
    source = re.sub(r"^ответ\s*:\s*", "", source).rstrip(".!")
    # Запятая без пробела внутри числа — десятичная. Списки разделяют «и»,
    # «или», точка с запятой или запятая перед пробелом/обозначением величины.
    # Сначала разделяем список, затем читаем каждый атом: вложенная регулярка
    # списка позволяла бы экспоненциальный перебор десятичных запятых.
    atoms = re.split(r"\s+(?:и|или)\s+|\s*;\s*|,\s+|,(?=[а-яёa-z])", source)
    return all(_short_scalar(atom.strip().rstrip(".")) for atom in atoms)


def _short_scalar(source: str) -> bool:
    source = re.sub(r"^" + _LABEL_NAME + r"\s*=\s*", "", source)
    source = re.sub(r"^минус\s+", "-", source)
    if "/" in source:
        rate = re.fullmatch(r"-?\d+(?:[.,]\d+)?\s*([а-яёa-z]+\s*/\s*[а-яёa-z]+)", source)
        if rate and _unit_after(rate[1]) in _RATES.values():
            return True
        mixed = re.fullmatch(r"-?\d+[ \t]+(\d+)\s*/\s*(\d+)(?:\s*[%°а-яёa-z]+)?", source)
        if mixed:
            return 0 < int(mixed[1]) < int(mixed[2])
    numeric = re.fullmatch(
        r"-?\d+(?:[.,]\d+)?(?:\s*/\s*(\d+(?:[.,]\d+)?))?"
        r"(?:\s*[%°]|\s*([а-яёa-z]+[²³]?))?", source,
    )
    if numeric:
        return (numeric[1] is None or _as_float(numeric[1]) != 0) and numeric[2] not in NUMERAL_WORDS
    words = source.removeprefix("-").split()
    if not words:
        return False
    if words[-1] not in NUMERAL_WORDS:
        if re.fullmatch(r"пол-[а-яё]+", words[-1]) and len(words) == 1:
            return True
        if not re.fullmatch(r"[а-яёa-z]+[²³]?|[%°]", words.pop()):
            return False
    if not words:
        return False
    if words[-1] in _PARTS:
        return len(words) == 1 or (_PARTS[words[-1]][0] < 1 and _cardinal(words[:-1]) is not None)
    if words[-1] in _COUNT_SCALES:
        return _cardinal(words[:-1]) is not None
    return _cardinal(words) is not None
