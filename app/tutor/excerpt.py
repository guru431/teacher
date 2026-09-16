"""Какой кусок главы уходит в контекст модели.

Связь с учебником была, а вот выбор места — нет: подсказка получала первые
4000 знаков главы, тест — первые 3000. Глава распознанного учебника занимает
десятки тысяч знаков (а «Весь учебник» — всю книгу), поэтому правило из её
середины не попадало в контекст, даже если ребёнок спрашивал именно о нём, а
повторные тесты проверяли преимущественно введение.

Отбор нарочно простой — совпадение слов, — и вектора здесь не нужны: глава уже
подтверждена родителем, выбирать надо внутри неё, а не по всей библиотеке.
"""

import re

# Абзацы короче этого — заголовки, подписи к рисункам и обрывки: своим куском
# они не бывают, но соседний абзац ими не портится.
MIN_PARAGRAPH = 40
# Слова короче трёх букв («на», «из») совпадают у любых двух текстов.
MIN_WORD = 3


def paragraphs(text: str) -> list[str]:
    """Глава кусками. Пустая строка — граница абзаца, как в исходном PDF."""
    found = [piece.strip() for piece in re.split(r"\n\s*\n", text or "")]
    return [piece for piece in found if piece]


def _words(text: str) -> set[str]:
    return {
        word
        for word in re.split(r"[^\w-]+", (text or "").casefold())
        if len(word) >= MIN_WORD
    }


def about(text: str, query: str, *, limit: int) -> str:
    """Куски главы, относящиеся к вопросу. Порядок — как в учебнике.

    Если ничего не совпало (запрос короткий, глава про другое), возвращается
    начало главы — прежнее поведение: оно хуже прицельного куска, но лучше
    пустоты.
    """
    text = text or ""
    if len(text) <= limit:
        return text

    asked = _words(query)
    pieces = paragraphs(text)
    if not asked or not pieces:
        return text[:limit]

    scored = [
        (len(asked & _words(piece)), position)
        for position, piece in enumerate(pieces)
        if len(piece) >= MIN_PARAGRAPH
    ]
    picked = sorted(
        (position for hits, position in sorted(scored, reverse=True) if hits),
    )
    if not picked:
        return text[:limit]

    # Соседние абзацы идут подряд и без разрыва: правило часто разорвано на
    # объяснение и пример, и второй без первого не читается.
    chosen: list[str] = []
    spent = 0
    previous: int | None = None
    for position in picked:
        piece = pieces[position]
        if spent + len(piece) > limit:
            break
        if previous is not None and position != previous + 1:
            chosen.append("…")
        chosen.append(piece)
        spent += len(piece)
        previous = position
    return "\n\n".join(chosen) if chosen else text[:limit]


def spread(text: str, *, limit: int) -> str:
    """Куски по всей главе поровну — для теста, который проверяет её целиком.

    Тест по началу главы — это тест по введению: сколько его ни повторяй,
    вторая половина темы не проверяется никогда.
    """
    text = text or ""
    if len(text) <= limit:
        return text

    pieces = [piece for piece in paragraphs(text) if len(piece) >= MIN_PARAGRAPH]
    if not pieces:
        return text[:limit]

    chosen: list[str] = []
    spent = 0
    # Шаг подбирается так, чтобы куски легли по всей главе, а не сгрудились в
    # начале: берётся каждый N-й абзац, где N — длина главы, делённая на бюджет.
    average = max(sum(len(piece) for piece in pieces) // len(pieces), 1)
    step = max(len(pieces) // max(limit // average, 1), 1)
    for piece in pieces[::step]:
        if spent + len(piece) > limit:
            break
        chosen.append(piece)
        spent += len(piece)
    return "\n\n…\n\n".join(chosen) if chosen else text[:limit]
