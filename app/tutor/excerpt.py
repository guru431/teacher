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
# На сколько частей режется абзац, НЕ ПОМЕСТИВШИЙСЯ в бюджет. Резать ровно по
# бюджету бессмысленно: такой кусок либо занимает его целиком, либо не берётся
# вовсе — выбирать внутри него нечего, и «куски по всей главе» превращаются в
# один кусок. Помещающиеся абзацы не трогаются: рвать целое объяснение там,
# где оно и так уместилось, значит терять его половину при отборе.
SPLIT_PARTS = 4
# Где разрешено рвать длинный абзац: конец предложения или перевод строки.
_BREAK = re.compile(r"(?<=[.!?])\s|\n")
# Чего стоит склейка двух кусков: `\n\n…\n\n` — пять знаков в самом дорогом
# случае. Считается вместе с самими куском, иначе бюджет — это бюджет текста, а
# не результата: склейка добавляла к нему по несколько знаков на кусок, и для
# предела контекста модели (`CHAPTER_TEXT_LIMIT`) он переполнялся всегда.
GLUE = len("\n\n…\n\n")


def paragraphs(text: str) -> list[str]:
    """Глава кусками. Пустая строка — граница абзаца, как в исходном PDF."""
    found = [piece.strip() for piece in re.split(r"\n\s*\n", text or "")]
    return [piece for piece in found if piece]


def _cut(piece: str, size: int) -> list[str]:
    """Разрезать слишком длинный кусок по границам предложений."""
    parts: list[str] = []
    rest = piece
    while len(rest) > size:
        breaks = [found.start() for found in _BREAK.finditer(rest[:size])]
        # Ни точки, ни перевода строки в пределах размера — режем по слову, а
        # если и его нет (сплошная строка), по самому размеру.
        edge = breaks[-1] if breaks else rest.rfind(" ", 0, size)
        if edge <= 0:
            edge = size
        parts.append(rest[:edge].strip())
        rest = rest[edge:].lstrip()
    parts.append(rest.strip())
    return [part for part in parts if part]


def _pieces(text: str, *, limit: int) -> list[str]:
    """Куски главы, каждый из которых помещается в бюджет.

    Пустая строка — не единственная разметка, которая встречается на практике:
    распознанный PDF часто отдаёт главу одним абзацем с одиночными переводами
    строк. Такой «абзац» длиннее любого бюджета, и оба отбора сваливались в
    запасной путь `text[:limit]` — то есть в начало главы независимо от того,
    о чём спрашивали и что обещал тест «по всей главе».
    """
    size = max(limit // SPLIT_PARTS, MIN_PARAGRAPH)
    return [
        part
        for piece in paragraphs(text)
        for part in (_cut(piece, size) if len(piece) > limit else [piece])
    ]


def _words(text: str) -> set[str]:
    return {
        word.rstrip("ьи")[:6] if re.fullmatch(r"[а-я]+", word) else word
        for word in re.split(r"[^\w-]+", (text or "").casefold().replace("ё", "е"))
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
    pieces = _pieces(text, limit=limit)
    if not asked or not pieces:
        return text[:limit]

    scored = [
        (len(asked & _words(piece)), position)
        for position, piece in enumerate(pieces)
    ]
    # Бюджет тратится СНАЧАЛА на самые подходящие куски и только потом они
    # возвращаются в порядок учебника. Прежде порядок восстанавливался до
    # ограничения бюджета: ранний кусок с одним совпадением занимал место, а
    # точный из конца главы не попадал в контекст вовсе, сколько бы о нём ни
    # спрашивали. Не поместившийся кусок не обрывает отбор — следующий за ним
    # может оказаться короче.
    picked: list[int] = []
    spent = 0
    for hits, position in sorted(scored, key=lambda pair: (-pair[0], pair[1])):
        if not hits:
            break
        cost = len(pieces[position]) + (GLUE if picked else 0)
        if spent + cost > limit:
            continue
        picked.append(position)
        spent += cost
    if not picked:
        return text[:limit]

    return _join_pieces(pieces, sorted(picked))


def _join_pieces(pieces: list[str], positions: list[int]) -> str:
    # Соседние абзацы идут подряд и без разрыва: правило часто разорвано на
    # объяснение и пример, и второй без первого не читается.
    chosen: list[str] = []
    previous: int | None = None
    for position in positions:
        if previous is not None and position != previous + 1:
            chosen.append("…")
        chosen.append(pieces[position])
        previous = position
    return "\n\n".join(chosen)


def spread(text: str, *, limit: int) -> str:
    """Куски по всей главе поровну — для теста, который проверяет её целиком.

    Тест по началу главы — это тест по введению: сколько его ни повторяй,
    вторая половина темы не проверяется никогда.
    """
    text = text or ""
    if len(text) <= limit:
        return text

    pieces = _pieces(text, limit=limit)
    available = [
        position for position, piece in enumerate(pieces) if len(piece) >= MIN_PARAGRAPH
    ]
    if not available:
        return text[:limit]

    picked: list[int] = []
    spent = 0
    # Шаг подбирается так, чтобы куски легли по всей главе, а не сгрудились в
    # начале: берётся каждый N-й абзац, где N — длина главы, делённая на бюджет.
    # Не поместившийся кусок пропускается, а не обрывает отбор, как и в
    # `about`: один длинный пример в начале оставлял тест без конца главы.
    average = sum(len(pieces[position]) for position in available) // len(available)
    step = max(len(available) // max(limit // average, 1), 1)
    for position in available[::step]:
        cost = len(pieces[position])
        if picked:
            cost += len("\n\n") if position == picked[-1] + 1 else GLUE
        if spent + cost > limit:
            continue
        picked.append(position)
        spent += cost
    return _join_pieces(pieces, picked) if picked else text[:limit]
