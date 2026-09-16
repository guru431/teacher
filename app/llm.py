"""Роутер моделей: кто отвечает, сколько это стоило и когда пора остановиться.

Local-first. Диалог идёт на Ollama (`storage-host`), потому что он бесплатен и
работает всегда; облако остаётся для ролей, где качество решает, и включается
только при известной цене и незакрытом дневном лимите.

Три правила, из-за которых этот модуль вообще существует:

1. **Учёт расхода обязателен с первого вызова.** Таблица `llm_usage` заведена
   в фундаменте и до сих пор пустовала: любой вызов модели без записи в неё
   означает, что деньги тратятся вслепую.
2. **Fail-closed при неизвестной цене.** Если для модели нет цены в таблице,
   облачный вызов не делается вовсе — иначе «неизвестно» на практике значит
   «сколько угодно».
3. **Ошибка модели — это не пятисотка.** Ребёнку показывается «помощник сейчас
   не отвечает», разбор остаётся на экране, а причина уходит в журнал.
"""

import json
import logging
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from app.clock import now, today as local_today
from app.features import note_role

log = logging.getLogger("teacher.llm")

OLLAMA_URL = "http://gateway.example.com:30000/api/chat"
# Модель держится в памяти между репликами: первый вызов грузит её 11 секунд,
# следующие отвечают за секунду. Без этого каждая подсказка стоила бы паузы,
# после которой ребёнок уходит.
KEEP_ALIVE = "30m"
# Ответ ограничен: подсказка длиной в страницу — это уже объяснение вместо
# наводящего вопроса, а ждать её ребёнок не станет.
MAX_TOKENS = 400
TIMEOUT_SECONDS = 90

# Роль → модель. Замер 2026-09-06 на storage-host: gemma4:12b отвечает осмысленным
# наводящим вопросом за ~1 секунду на 20 токенов после прогрева; qwen3.6:35b
# сильнее, но 36B на той же машине заметно медленнее, а диалог интерактивный.
# С 2026-09-16 выбора и нет: 35b удалена из Ollama, gemma4:12b осталась одна.
ROLES = {
    "dialog": "gemma4:12b",
    "solver": "gemma4:12b",
    "practice": "gemma4:12b",
    "quiz": "gemma4:12b",
    "vision": "gemma4:12b",
}

# Цена за миллион токенов. Локальные модели стоят ноль — электричество считает
# не этот модуль. Облачные добавляются сюда вместе с ключом, иначе fail-closed.
PRICES = {
    "gemma4:12b": (0.0, 0.0),
}

DAILY_LIMIT_USD = 1.0


class LLMUnavailable(RuntimeError):
    """Модель не ответила. Экран остаётся живым, разбор не теряется."""


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    tokens_in: int
    tokens_out: int
    cost: float


def spent_today(conn: sqlite3.Connection, today: str) -> float:
    total = conn.execute(
        "SELECT COALESCE(SUM(cost_estimate), 0) FROM llm_usage WHERE created_at >= ?",
        (today,),
    ).fetchone()[0]
    return float(total)


def _price(model: str) -> tuple[float, float] | None:
    return PRICES.get(model)


def ask(
    conn: sqlite3.Connection,
    role: str,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.3,
    max_tokens: int = MAX_TOKENS,
    images: list[str] | None = None,
    timeout: float | None = None,
) -> Reply:
    """Спросить модель, отвечающую за эту роль, и записать расход.

    `messages` — список `{"role": "system"|"user"|"assistant", "content": ...}`.
    Ответ возвращается целиком: потокового вывода на страницах нет, потому что
    нет ни строки JavaScript, а форма отдаёт готовый экран.

    `timeout` — сколько ещё можно ждать ЭТОТ вызов; своего предела он не
    поднимает, только опускает. Нужен там, где у запроса есть общий бюджет на
    несколько вызовов подряд (пакет вложений): без него каждый из них честно
    ждал своё, а сумма выходила за время, отпущенное запросу.
    """
    model = ROLES.get(role)
    if model is None:
        raise LLMUnavailable(f"роль «{role}» не описана в ROLES")

    price = _price(model)
    if price is None:
        # Fail-closed: неизвестная цена — это не «бесплатно», а «неизвестно».
        raise LLMUnavailable(f"для модели {model} не задана цена — вызов отменён")

    today = local_today().isoformat()
    if price != (0.0, 0.0) and spent_today(conn, today) >= DAILY_LIMIT_USD:
        raise LLMUnavailable("дневной лимит расхода исчерпан")

    payload = {
        "model": model,
        "messages": _with_images(messages, images),
        "stream": False,
        # Thinking-модели без этого возвращают пустой `content`, а рассуждения
        # кладут в отдельное поле: замер 2026-09-06 дал пустой ответ на оба
        # локальных семейства, пока thinking не выключили.
        "think": False,
        "keep_alive": KEEP_ALIVE,
        "options": {"temperature": temperature, "num_predict": max_tokens},
    }

    started = time.monotonic()
    try:
        request = urllib.request.Request(
            OLLAMA_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        waiting = TIMEOUT_SECONDS if timeout is None else min(TIMEOUT_SECONDS, timeout)
        with urllib.request.urlopen(request, timeout=waiting) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
        # В журнал — тип и роль, без текста задачи: он школьный, но всё же детский.
        log.warning("llm: роль %s, модель %s не ответила (%s)", role, model, type(error).__name__)
        # Исход настоящей операции — то, из чего экран «Система» узнаёт,
        # работает ли функция. Опрашивать модель по расписанию нельзя: это
        # секунды ожидания и загрузка модели без повода.
        note_role(conn, role, ok=False, moment=now())
        raise LLMUnavailable("помощник сейчас не отвечает") from error

    tokens_in = int(body.get("prompt_eval_count") or 0)
    tokens_out = int(body.get("eval_count") or 0)
    cost = (tokens_in * price[0] + tokens_out * price[1]) / 1_000_000

    text = (body.get("message") or {}).get("content", "").strip()
    if not text:
        # Расход пишется и здесь: модель ответила, токены посчитаны и оплачены —
        # то, что ответ оказался пустым, денег не возвращает. Прежний порядок
        # проверял текст до записи, и «запись КАЖДОГО вызова» была неправдой
        # ровно для тех вызовов, которые чаще всего и повторяют.
        _record(conn, model, tokens_in, tokens_out, cost)
        log.warning("llm: роль %s вернула пустой ответ", role)
        note_role(conn, role, ok=False, moment=now())
        raise LLMUnavailable("помощник сейчас не отвечает")

    _record(conn, model, tokens_in, tokens_out, cost)
    note_role(conn, role, ok=True, moment=now())
    log.info(
        "llm: роль %s, модель %s, %d+%d токенов, %.1f с",
        role, model, tokens_in, tokens_out, time.monotonic() - started,
    )
    return Reply(text=text, model=model, tokens_in=tokens_in, tokens_out=tokens_out, cost=cost)


def _with_images(messages: list[dict[str, str]], images: list[str] | None) -> list[dict]:
    """Картинки цепляются к последней реплике ребёнка — так их ждёт Ollama."""
    if not images:
        return messages
    prepared = [dict(message) for message in messages]
    prepared[-1]["images"] = images
    return prepared


def _record(
    conn: sqlite3.Connection, model: str, tokens_in: int, tokens_out: int, cost: float
) -> None:
    """Расход пишется всегда, даже нулевой.

    Ноль у локальной модели — это не «нечего записывать»: по этим строкам видно,
    сколько разборов сделано и какой моделью, а родительский дашборд считает
    нагрузку именно отсюда.
    """
    conn.execute(
        "INSERT INTO llm_usage (provider, model, tokens_in, tokens_out, cost_estimate,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("ollama", model, tokens_in, tokens_out, cost, now().isoformat()),
    )
    conn.commit()
