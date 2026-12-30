"""Что считать одним и тем же числом — общее для стража и для сверки ответа.

Проверяется не «правильно ли работает регулярка», а обещания раздела 4
спецификации: числительные, дроби, проценты и записи с разной точностью — это
записи одного числа, а не разные ответы.
"""

import pytest

from app.tutor.numbers import same_answer, share_a_number


@pytest.mark.parametrize(
    ("given", "expected", "same"),
    [
        # Одно и то же число разными записями.
        ("1,5", "1.5", True),
        ("0.50", "0,5", True),
        ("пятнадцать", "15", True),
        ("двадцать восемь", "28", True),
        ("1/2", "0,5", True),
        ("50 %", "0.5", True),
        ("1/2 %", "0,005", True),
        ("1/2 процента", "0,005", True),
        ("1/2 процента", "0,5", False),
        ("полтора", "1,5", True),
        ("четверть", "0.25", True),
        # Числительное перед долей — её числитель, а не отдельное число.
        ("две трети", "2/3", True),
        ("три четверти", "0,75", True),
        ("минус две трети", "-2/3", True),
        ("две трети", "2 и 1/3", False),
        # Ребёнок округлил — это решение, а не ошибка.
        ("0,67", "2/3", True),
        # А это уже другое число.
        ("15", "14,6", False),
        ("12", "15", False),
        # Несколько чисел: сверяются все, а не последнее.
        ("x=2, y=3", "2 и 3", True),
        ("y=3, x=2", "2 и 3", True),
        ("15 яблок и 3 груши", "15 и 3", True),
        ("3", "2/3", False),
        ("15", "15 яблок и 3 груши", False),
        # Ответ словом.
        ("подлежащее", "Подлежащее", True),
        ("сказуемое", "подлежащее", False),
        ("нет", "Нет.", True),
        ("15 метров", "15 м", True),
        ("15 метров", "15 сантиметров", False),
        ("15 метров", "15 см", False),
        ("15 км/ч", "15 километров/час", True),
        # Порядок слов не важен, как и порядок чисел; а вот состав — важен.
        ("Ока, Волга", "Волга, Ока", True),
        ("Волга", "Волга, Ока", False),
    ],
)
def test_records_of_one_number_count_as_one_answer(given, expected, same):
    assert same_answer(given, expected) is same


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # Процент — это доля, а не само число: прежде «50 %» имело сразу два
        # значения и сходилось и с 0,5, и с 50.
        ("50 %", "50"),
        ("50", "50 %"),
        # Допуск округления брался по числу знаков у того, кто отвечает, —
        # поэтому короткая запись подходила к любой длинной.
        ("0,1", "0,14"),
        ("0,2", "0,17"),
        # Числа потеряли связь с обозначениями: набор один, ответ другой.
        ("x=3, y=2", "x=2, y=3"),
        # И с единицами измерения.
        ("15 см", "15 м"),
        ("2 ч", "2 мин"),
        # Аудит 2026-09-16: словесная ветка строила голое значение — без знака,
        # без единицы и без предмета счёта, — и эти три пары сходились.
        ("минус пять", "5"),
        ("пять см", "5 м"),
        ("15 груш и 3 яблока", "15 яблок и 3 груши"),
    ],
)
def test_answers_that_differ_are_not_counted_as_one(given, expected):
    """Ответы, различающиеся математически, не объявляются одним и тем же.

    Каждая пара здесь воспроизведена аудитом: сверка отвечала `True`, задача
    засчитывалась решённой, и мастерство темы росло на ошибке.
    """
    assert same_answer(given, expected) is False


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # Знак словом читается наравне со знаком-символом.
        ("минус пять", "минус 5"),
        ("минус пять", "-5"),
        # Единица за числительным — такая же единица.
        ("пять см", "5 см"),
        ("пять", "5 см"),
        # Предмет счёта сверяется только при нескольких числах, и сверяется по
        # основе: падеж у него в каждом ответе свой.
        ("15 яблок и 3 груши", "15 яблоко и 3 груша"),
        # При одном числе предмет не решает ничего: отвергать верное «15» из-за
        # того, что ребёнок назвал предмет иначе, чем учебник, нельзя.
        ("15 яблок", "15 фруктов"),
    ],
)
def test_worded_numbers_keep_their_sign_unit_and_object(given, expected):
    assert same_answer(given, expected) is True


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # Единицу, которую ребёнок не написал, сверка прощает: голое число —
        # обычная детская запись, а не другой ответ.
        ("15", "15 см"),
        ("15 см", "15"),
        ("15 см", "15 см"),
        # Обозначения сверяются, только если они есть с обеих сторон.
        ("2 и 3", "x=2, y=3"),
        ("x=2, y=3", "x=2, y=3"),
    ],
)
def test_missing_unit_or_label_does_not_make_the_answer_wrong(given, expected):
    assert same_answer(given, expected) is True


def test_answer_without_numbers_is_not_called_wrong():
    """«Не знаю» при числовом эталоне — это «сверить нечем», а не «неверно».

    Разница видна ребёнку: «неверно» — неправда о его работе, а просьба
    написать ответ числом ведёт дальше.
    """
    assert same_answer("не знаю", "15") is None
    assert same_answer("", "15") is None


@pytest.mark.parametrize(
    ("reply", "answer", "leaks"),
    [
        ("Получается пятнадцать яблок", "15", True),
        ("Это ровно половина", "0,5", True),
        ("Выходит 50 %", "0.5", True),
        ("Раздели 150 на 10", "15", False),
        ("В задаче 20 яблок, подумай о четвертях", "15", False),
    ],
)
def test_guard_sees_the_same_records_as_the_check(reply, answer, leaks):
    """Страж обязан узнавать те же записи, что засчитывает проверка.

    Знай он меньше, он пропускал бы на экран ровно то, что проверка считает
    верным ответом, — то есть готовое решение.
    """
    assert share_a_number(reply, answer) is leaks


def test_typographic_minus_is_a_minus():
    """«−5» со знаком U+2212 читался как 5: регулярки знали только дефис.

    Этот знак ставят учебники, распознанный текст и сами модели — и страж
    пропускал «Получается −5» при эталоне «-5», а сверка засчитывала «5».
    """
    assert same_answer("−5", "-5") is True
    assert same_answer("−5", "5") is False
    assert share_a_number("Получается −5", "-5") is True


def test_a_hyphen_right_after_a_digit_is_not_a_sign():
    """«20-15» — вычитание, диапазон или дата, а не 20 и −15.

    Та же запись с пробелами читалась верно, а слитная прятала число от стража:
    эталон «15» в реплике «20-15» он не узнавал.
    """
    assert share_a_number("Посчитай 20-15", "15") is True
    assert same_answer("3-5", "3 и 5") is None
    assert same_answer("1-1/2", "1 и 1/2") is None
    # Настоящий минус остаётся минусом.
    assert same_answer("x=-5", "5") is False
    assert same_answer("-5", "-5") is True


def test_worded_minus_between_numbers_is_subtraction():
    """«20 минус 15» — то же, что «20 - 15»: вычитание, а не 20 и −15.

    Дефис между числами знаком уже не считался, а слово «минус» — всегда, и
    страж не узнавал эталон «15» в реплике «20 минус 15».
    """
    assert share_a_number("Посчитай 20 минус 15", "15") is True
    assert share_a_number("Двадцать минус пятнадцать", "15") is True
    assert share_a_number("Отрежь 20 см минус 15 см", "15 см") is True
    # Знак перед числом остаётся знаком.
    assert same_answer("x = минус 5", "-5") is True
    assert same_answer("2 и минус 3", "2 и -3") is True


def test_zero_denominator_does_not_swallow_the_numerator():
    """«5/0» не дробь, но и не пустое место: числитель пропадал вместе с ней."""
    assert share_a_number("Подели 5/0 — так нельзя", "5") is True


def test_half_is_read_only_in_a_hyphenated_word():
    """«пол» читалось половиной само по себе, а «пол-литра» не читалось вовсе.

    Токен режется по `[\\w-]+`, и «пол-литра» — одно слово, которого в словаре
    долей нет. Зато «помой пол» давало лишнее число 0,5: страж видел его в
    реплике про уборку, а сверка сбивалась на количестве чисел.
    """
    assert share_a_number("Помой пол в комнате", "0,5") is False
    assert same_answer("пол-литра", "0,5") is True
    assert share_a_number("Осталось пол-яблока", "0,5") is True


@pytest.mark.parametrize("text", ["минус. Пять", "минус — пять"])
def test_worded_minus_does_not_jump_over_punctuation(text):
    """«минус» закончил фразу, а «пять» начало новую — это 5, а не −5.

    Цифровая ветка так и читала (`_MINUS_BEFORE` пускает между словом и
    числом только пробелы), а словесная переносила знак через точку и тире.
    """
    assert share_a_number(text, "5") is True
    assert same_answer(text, "5") is None


@pytest.mark.parametrize(("given", "expected"), [
    ("2^3", "3^2"), ("2 < 3", "2 > 3"), ("не 15", "15"),
    ("двести один", "1"), ("миллион пять", "5"), ("двести один один", "202"),
])
def test_partial_or_unsupported_answer_cannot_be_accepted(given, expected):
    assert same_answer(given, expected) is not True


@pytest.mark.parametrize(("given", "expected"), [
    ("двести один", "201"), ("две тысячи триста сорок пять", "2345"),
    ("минус девятьсот", "-900"), ("тысяча", "1000"),
    ("девятьсот девяносто девять тысяч девятьсот девяносто девять", "999999"),
])
def test_school_cardinals_are_shared_by_check_and_guard(given, expected):
    assert same_answer(given, expected) is True
    assert share_a_number("Ответ: " + given, expected) is True


def test_guard_blocks_a_complete_answer_in_hundreds():
    from app.tutor.guard import leaks_answer
    assert leaks_answer("Ответ: двести", "200", stage=2) is True


def test_ambiguous_long_numeric_list_is_not_partially_parsed():
    assert same_answer("1," * 80 + "?", "1") is None


def test_worded_percentages_keep_the_same_value_for_check_and_guard():
    assert same_answer("двести процентов", "2") is True
    assert same_answer("пять %", "0,05") is True
    assert share_a_number("Ответ: двести процентов", "2") is True


def test_worded_numbers_keep_variable_names_including_negative_values():
    assert same_answer("x=три, y=два", "x=два, y=три") is False
    assert same_answer("x=минус три, y=минус два", "x=минус два, y=минус три") is False
    assert same_answer("x=две трети", "x=2/3") is True


@pytest.mark.parametrize(("given", "expected"), [
    ("три пятых", "3/5"), ("три четвёртых", "3/4"), ("одна десятая", "0,1"),
    ("два десятка", "20"), ("три сотни", "300"),
    ("2 3/5", "13/5"), ("-1 1/2", "-1,5"), ("1\u00a0500", "1500"),
    ("х = 5", "x = 5"), ("у = 3, х = 2", "x = 2, y = 3"),
    ("5, x = 5", "x = 5, y = 5"), ("5, 5 см", "5 см, 5 м"),
    ("береза", "берёза"), ("15см", "15 см"), ("60км/ч", "60 км/ч"),
    ("15 руб., 20 коп.", "15 руб, 20 коп"), ("x1 = 2", "х1 = 2"),
    ("x1 = 2", "2"), ("1 500/600", "11/6"),
    (r"$\frac{3}{4}$", "3/4"), (r"$50\%$", "0,5"), ("–5", "-5"),
])
def test_school_notation_remains_checkable(given, expected):
    assert same_answer(given, expected) is True


@pytest.mark.parametrize(("given", "expected"), [
    ("три пятых", "3"), ("три четвёртых", "3"), ("одна десятая", "1"),
    ("два десятка", "2"), ("три сотни", "3"),
])
def test_fraction_and_scale_words_are_part_of_the_value(given, expected):
    assert same_answer(given, expected) is False
