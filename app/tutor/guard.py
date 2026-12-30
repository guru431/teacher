"""Страж: не дать готовому ответу попасть на экран ребёнка.

Главная защита не здесь, а в устройстве разбора: ответ задачи (`task.answer`)
в контекст модели не кладётся вовсе — того, чего в контексте нет, оттуда и не
утечёт. Этот модуль — второй замок на случай, когда модель угадала ответ сама
или ребёнок сам назвал его в сообщении.

Проверка детерминированная и нарочно узкая: числа из эталона, встреченные в
реплике отдельными числами. Спецификация (раздел 4) прямо предупреждает, что
такой страж и пропускает верную подсказку в другой формулировке, и способен
заблокировать безобидный пример с тем же числом, поэтому он не «идеальный
фильтр». Измеримо здесь другое: доля СРАБОТАВШИХ блокировок — каждый вердикт
пишется в `message`, и родитель видит её на дашборде. Пропущенный ответ система
не видит вовсе, поэтому «долей утечек» это называть нельзя.
"""

import re

from app.tutor.numbers import NUMERAL_WORDS, readings, share_a_number

# Слова, которыми модель выдаёт решение прямым текстом, даже не назвав числа.
# После них — цифра либо числительное: «Ответ: пятнадцать» выдаёт решение ровно
# так же, как «Ответ: 15», а прежний шаблон требовал именно цифру. Минус —
# и дефисом, и типографским знаком U+2212: модели пишут оба. «пол-» — отдельно:
# половина читается только в слове через дефис («пол-литра»).
_GIVEAWAY = re.compile(
    r"\b(ответ|итог|получается|получаем|равно|равняется|результат)\b"
    r"[\s:=«„“\"(]*[—–-]?\s*"
    r"(?:[-−–—]?\d|\\(?:d|t)?frac\s*\{|пол-|(?:"
    + "|".join(sorted(NUMERAL_WORDS, key=len, reverse=True)) + r")\b)",
    re.IGNORECASE,
)
_SHORT_ANSWER_MARKER = re.compile(
    r"\b(?:ответ|итог|результат|(?:правильное\s+)?слово|получается|будет|букв[ауеы])"
    r"[\s:=—–\-«„“\"(]*$", re.IGNORECASE,
)
_LIST_MARK = re.compile(r"^[ \t]*(\d{1,2})[.)][ \t]+(?=\S)", re.MULTILINE)
_WORDS = re.compile(r"[^\w-]+")
_WORD_ENDING = re.compile(
    r"(?<=[а-я]{4})(?:его|ему|ого|ому|ыми|ими|ами|ями|ье|ья|ий|ый|ой|ая|ое|ее|"
    r"ые|ие|ым|им|ом|ем|ей|ах|ях|ов|ев|ам|ям|а|я|ы|и|у|ю|е|о)$"
)
_FLEETING_VOWEL = re.compile(r"(?<=[бвгджзклмнпрстфхцчшщ])[ео](?=[бвгджзклмнпрстфхцчшщ]$)")

REPLACEMENT = (
    "Подсказка получилась слишком похожей на готовый ответ, и я её убрал. "
    "Попробуй сделать шаг сам или ещё раз попроси подсказку."
)

# Единственная ступень, которая ТРЕБУЕТ доведённого до конца примера — на
# других числах и вместе с его ответом (`dialog.STAGES[3]`). Только на ней
# снимается грубый признак «равно рядом с числом»: снимать его везде, где есть
# эталон, — значит выключать защиту и там, где никакого примера не заказывали.
WORKED_EXAMPLE_STAGE = 3


def _without_list_marks(text: str) -> str:
    marks = list(_LIST_MARK.finditer(text))
    if len(marks) >= 2 and [int(mark[1]) for mark in marks] == list(range(1, len(marks) + 1)):
        return _LIST_MARK.sub("", text)
    return text


def _word_keys(text: str) -> set[str]:
    keys = set()
    for word in _WORDS.split(text):
        if len(word) > 2:
            stem = _WORD_ENDING.sub("", word)
            # Беглая гласная: «Египет» → «Египта», «песок» → «песка».
            keys.add(_FLEETING_VOWEL.sub("", stem) if len(stem) >= 5 else stem)
    return keys


def leaks_answer(reply: str, answer: str | None, *, stage: int | None = None) -> bool:
    """Реплика выдаёт эталонный ответ?

    Числа сравниваются как числа, а не как подстроки: «15» внутри «150» — не
    совпадение, «1,5» и «1.5» — одно и то же, «0,50» и «0,5» — тоже, а
    «пятнадцать», «1/2» и «50 %» узнаются наравне с цифрами. Разбор общий со
    сверкой ответа (`app.tutor.numbers`): страж, знающий меньше проверки,
    пропускал бы на экран ровно те записи, которые она засчитывает.

    Текстовый ответ («подлежащее») по-прежнему ищется целым словом.

    `_GIVEAWAY` (слово «равно» рядом с числом) снимается только на ступени
    разбора похожего примера. Прежде он снимался при ЛЮБОМ непустом эталоне, и
    это выключало защиту на всех пяти ступенях сразу: код не знает, из чего
    получено число в реплике, а эталон бывает и неверным — solver, записавший
    для «2+2» ответ 5, пропускал на экран прямое «Ответ: 4».

    Гарантией это не является и на ступени 3: там полный разбор примера
    разрешён, и при ошибочном эталоне прямой ответ исходной задачи пройдёт.
    Главная защита — не здесь, а в том, что эталон в контекст не кладётся.
    """
    marked = re.sub(r"[*_`$]|\\[()]", "", reply.casefold().replace("ё", "е"))
    has_reference = bool(answer and answer.strip())
    if has_reference:
        numeric_reply = _without_list_marks(reply) if stage == 4 else reply
        if share_a_number(numeric_reply, answer):
            return True
        if not readings(answer):
            expected = answer.casefold().replace("ё", "е").strip().strip(".!?«»\"")
            words = _word_keys(expected)
            if words and words <= _word_keys(marked):
                return True
            if re.fullmatch(r"[а-яa-z]{1,2}(?:\s*[,;]\s*[а-яa-z]{1,2})*", expected):
                letters = r"\s*[,;]\s*".join(re.split(r"\s*[,;]\s*", expected))
                if re.fullmatch(letters, marked.strip().strip(".!?«»\"")):
                    return True
                for found in re.finditer(r"\b" + letters + r"\b", marked):
                    if _SHORT_ANSWER_MARKER.search(marked[:found.start()]):
                        return True

    return (stage != WORKED_EXAMPLE_STAGE or not has_reference) and bool(_GIVEAWAY.search(marked))


def screen(
    reply: str, answer: str | None, *, stage: int | None = None
) -> tuple[str, str]:
    """(что показать ребёнку, вердикт). Вердикт уходит в `message.guard_verdict`."""
    if leaks_answer(reply, answer, stage=stage):
        return REPLACEMENT, "redacted"
    return reply, "clean"
