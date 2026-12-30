"""Какой кусок главы уходит в контекст модели.

Глава распознанного учебника — десятки тысяч знаков, а в запрос помещаются
тысячи. От того, КАКИЕ именно, зависит, увидит ли помощник то правило, о
котором спрашивают, и проверит ли тест всю тему или одно её введение.
"""

from app.tutor import excerpt

# Наполнитель: длинный абзац без слов запроса. Нужен, чтобы глава заведомо не
# помещалась в бюджет — иначе отбор не включается вовсе.
FILLER = "В этом абзаце говорится о посторонних вещах и примерах из жизни. " * 3


def test_a_short_matching_rule_is_selected_on_its_own():
    rule = "Ноль не имеет обратного числа."
    chapter = "\n\n".join([FILLER, rule, FILLER])

    assert excerpt.about(chapter, "обратного числа", limit=100) == rule


def test_excerpt_matches_case_endings_and_yo():
    rule = "Дробь и её числитель записаны по-разному."
    chapter = "\n\n".join([FILLER, FILLER, rule])
    assert excerpt.about(chapter, "счёт дроби и ее числителя", limit=100) == rule


def test_a_precise_piece_at_the_end_wins_over_a_weak_one_at_the_start():
    """Бюджет тратился в порядке текста, а не по совпадениям.

    Позиции сортировались по порядку главы ДО ограничения бюджета: ранний
    кусок с одним совпадением занимал место, а точный из конца не попадал в
    контекст вовсе, сколько бы о нём ни спрашивали.
    """
    weak = "Площадь бывает разной, и об этом говорят на первом уроке. " * 2
    precise = (
        "Площадь прямоугольника равна произведению его длины на ширину. "
        "Это и есть искомое правило прямоугольника."
    )
    chapter = "\n\n".join([weak, FILLER, FILLER, precise])

    picked = excerpt.about(
        chapter, "площадь прямоугольника", limit=len(precise) + len(weak) // 2
    )

    assert "произведению его длины на ширину" in picked


def test_a_chapter_without_blank_lines_is_still_searchable():
    """Распознанный PDF часто отдаёт главу одним абзацем.

    Границы «пустая строка» в таком тексте нет вовсе, кусок получался длиннее
    бюджета, и отбор сваливался в `text[:limit]` — то есть в начало главы
    независимо от вопроса.
    """
    rule = "Периметр многоугольника — это сумма длин всех его сторон."
    chapter = "\n".join([FILLER] * 40 + [rule])

    picked = excerpt.about(chapter, "периметр многоугольника", limit=1000)

    assert rule in picked
    assert len(picked) <= 1000, "бюджет соблюдён вместе с разделителями"


def test_a_test_over_the_whole_chapter_reaches_its_end():
    """«Куски по всей главе» на сплошном тексте были первыми N знаками.

    Тест по началу главы — это тест по введению: сколько его ни повторяй,
    вторая половина темы не проверяется никогда.
    """
    chapter = "\n".join(
        [f"Абзац номер {number}. {FILLER}" for number in range(40)]
    )

    picked = excerpt.spread(chapter, limit=1500)

    assert "Абзац номер 0." in picked
    assert any(f"Абзац номер {number}." in picked for number in range(25, 40)), (
        "конец главы тоже попал в выборку"
    )
    assert len(picked) <= 1500, "склейка «…» тоже считается бюджетом"


def test_a_piece_that_does_not_fit_does_not_cut_off_the_rest_of_the_chapter():
    """Один длинный кусок обрывал выборку «по всей главе».

    `spread` останавливался на первом не поместившемся куске, и остаток бюджета
    пропадал, хотя дальше шли короткие куски, — до конца главы тест не доходил.
    `about` в том же случае уже шёл дальше.
    """
    limit = 1000
    long = "Длинный пример с подробным разбором. " * 26
    tail = "Последнее правило главы: проверяй ответ прикидкой."
    chapter = "\n\n".join([
        "Начало главы: вводный абзац о предмете и его истории.",
        long,
        "Середина главы: короткое правило про порядок действий.",
        "Ещё одно правило: умножение выполняется раньше сложения.",
        tail,
    ])
    assert len(long.strip()) < limit < len(chapter), "кусок помещается сам, но не вместе с первым"

    picked = excerpt.spread(chapter, limit=limit)

    assert tail in picked
    assert len(picked) <= limit


def test_many_small_pieces_do_not_overflow_the_budget():
    """Бюджет — это предел РЕЗУЛЬТАТА, а не суммы кусков.

    Куски склеиваются через `\\n\\n` и `…`, а в бюджет попадала только их
    собственная длина: чем больше кусков набралось, тем сильнее итог выходил за
    предел — а для подсказки этот предел и есть предел контекста модели.
    """
    limit = 600
    rule = "Площадь прямоугольника равна длине, умноженной на ширину номер {}."
    chapter = "\n\n".join(
        piece
        for number in range(12)
        for piece in (rule.format(number), FILLER)
    )

    picked = excerpt.about(chapter, "площадь прямоугольника", limit=limit)

    assert "Площадь прямоугольника" in picked
    assert "…" in picked, "куски шли не подряд — разделитель нужен"
    assert len(picked) <= limit


def test_spread_marks_only_actual_gaps():
    paragraphs = ["А" * 50, "Б" * 50, "Заголовок", "В" * 50, "Г" * 50]
    chapter = "\n\n".join(paragraphs)

    picked = excerpt.spread(chapter, limit=157)

    assert picked == f"{paragraphs[0]}\n\n{paragraphs[1]}\n\n…\n\n{paragraphs[3]}"


def test_short_chapters_go_whole():
    """Помещается целиком — и разбирать нечего."""
    assert excerpt.about("Короткое правило.", "правило", limit=100) == "Короткое правило."
    assert excerpt.spread("Короткое правило.", limit=100) == "Короткое правило."
