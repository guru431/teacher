"""Роутер моделей: кто отвечает, сколько это стоило и когда пора остановиться.

Все вызовы идут через шлюз LLM по имени роли. Облачные роли (диалог с
2026-09-18, сканы учебников) включаются только при известной цене и незакрытом
дневном лимите; снимки ребёнка читает локальная роль на `model-host`.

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
import os
import sqlite3
import time
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from http.client import HTTPException
from urllib.parse import urlsplit

from app.clock import day_starts_at, now, today as local_today
from app.features import note_role

log = logging.getLogger("teacher.llm")

# Шлюз LLM (2026-09-18). Прежде модуль ходил в локальную `gemma4:12b` родным
# API Ollama на `gateway.example.com:30000` — мимо шлюза, мимо учёта и мимо арбитража
# слотов GPU. Решение владельца: помощник переходит в облако через шлюз,
# приватного в школьных разборах нет.
#
# Потребитель знает адрес, свой ключ и ИМЯ РОЛИ. Какая модель стоит за ролью,
# решает the gateway configuration.
KEY_ENV = "GATEWAY_KEY_TEACHER"
# Кто считает токены — рядом с адресом, чтобы менялось вместе с ним. Пока
# модуль ходил в Ollama напрямую, в `llm_usage.provider` писалось «ollama», и
# после перехода на шлюз учёт врал: облачные токены с ненулевой ценой числились
# локальным провайдером, и ни отчёт, ни дашборд их не отличали.
PROVIDER = "gateway"
# Ответ ограничен: подсказка длиной в страницу — это уже объяснение вместо
# наводящего вопроса, а ждать её ребёнок не станет.
MAX_TOKENS = 400
TIMEOUT_SECONDS = 90

# Роль экрана → роль шлюза. Раньше здесь стояло имя модели, и смена модели
# означала правку этого словаря; теперь за `chat` отвечает конфигурация шлюза.
# Разделение по экранам сохранено: когда какому-то из них понадобится своя
# роль (например, сильнее для разбора задачи), меняется одна строка.
ROLES = {
    "dialog": "chat",
    "solver": "chat",
    "practice": "chat",
    "quiz": "chat",
    # Сканы учебника читает МУЛЬТИМОДАЛЬНАЯ роль. Свести её на `chat` нельзя:
    # за той стоит текстовая модель, и распознавание вернуло бы пустую
    # страницу — то есть книга собралась бы из пустых глав, ровно тот отказ,
    # который read_page() и научили отличать от «текста нет». Облако здесь
    # допустимо: изданная книга данных ребёнка не содержит.
    "vision": "vision",
    # Фото задачи — наоборот: на снимке бывают фамилия, номер школы, лицо, и
    # облачный путь для снимков закрыт до согласия родителя и обрезки
    # (docs/data-lifecycle.md). До 2026-09-29 фото шли в `vision` вместе со
    # сканами, то есть в Gemini. `local-vision` — веса на model-host, облачного
    # резерва у роли на шлюзе нет намеренно: занятый слот даёт отказ, а не
    # отправку наружу.
    "photo": "local-vision",
}

# Дневной расход оценивается по максимальной цене за миллион токенов среди
# развёртываний роли, отдельно для входа и выхода. Резерв `chat` дороже по выходу.
# У локальной роли цена синтетическая, по ней шлюз считает бюджет ключа.
# Тарифы сверяет `tests/test_spec_models.py` с действующим шлюзом.
PRICES = {
    "chat": (0.15, 0.75),
    "vision": (0.30, 2.50),
    "local-vision": (0.15, 0.60),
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
    day = date.fromisoformat(today)
    bounds = (day_starts_at(day), day_starts_at(day + timedelta(days=1)))
    total = conn.execute(
        "SELECT COALESCE(SUM(cost_estimate), 0) FROM llm_usage"
        " WHERE created_at >= ? AND created_at < ?",
        bounds,
    ).fetchone()[0]
    return float(total)


class GatewayConfigurationError(RuntimeError):
    """Адрес шлюза отсутствует или некорректен."""


def gateway_base_url() -> str:
    url = os.environ.get("LLM_GATEWAY_URL", "").strip().rstrip("/")
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("http", "https") and parts.hostname and not parts.username
                and parts.password is None and not parts.query and not parts.fragment):
            parts.port  # Проверка формата порта без запроса к шлюзу.
            return url
    except ValueError:
        pass
    raise GatewayConfigurationError("Задайте LLM_GATEWAY_URL — адрес шлюза с путём /v1.")


def budget_status(conn: sqlite3.Connection, day: date, *, chargeable: bool = True) -> str | None:
    uncertain = conn.execute(
        "SELECT 1 FROM llm_unaccounted WHERE created_at >= ? AND created_at < ? LIMIT 1",
        (day_starts_at(day), day_starts_at(day + timedelta(days=1))),
    ).fetchone()
    if uncertain:
        return "дневной бюджет закрыт: расход одного из вызовов неизвестен"
    if chargeable and spent_today(conn, day.isoformat()) >= DAILY_LIMIT_USD:
        return "дневной лимит расхода исчерпан"
    return None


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
    Ответ возвращается целиком: форма отдаёт готовый экран, без потока токенов.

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

    # Предел — потолок с припуском, а не точная граница: расход известен только
    # после ответа, поэтому одновременные вызовы проходят проверку до того, как
    # первый из них запишет стоимость. Перебор ограничен числом одновременных
    # вызовов (в семье это единицы) на цену одного — центы при пределе в доллар.
    # Резервировать оценку до вызова значило бы завести отдельные строки-брони,
    # их исправление после ответа и уборку тех, на которые ответ не пришёл.
    budget = budget_status(conn, local_today(), chargeable=price != (0.0, 0.0))
    if budget:
        raise LLMUnavailable(budget)

    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        # Без ключа шлюз ответит 401 после сетевого похода; отказ на месте
        # честнее и не заставляет ребёнка ждать таймаут.
        log.warning("llm: %s не задан — вызов роли %s отменён", KEY_ENV, role)
        note_role(conn, role, ok=False, moment=now())
        raise LLMUnavailable("помощник сейчас не отвечает")
    try:
        url = gateway_base_url() + "/chat/completions"
    except GatewayConfigurationError as error:
        log.error("llm: %s", error)
        note_role(conn, role, ok=False, moment=now())
        raise LLMUnavailable("помощник сейчас не настроен") from error

    payload = {
        "model": model,
        "messages": _with_images(messages, images),
        "stream": False,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    # `think`/`keep_alive`/`options` ушли вместе с родным API Ollama: это были
    # его параметры. Экономия рассуждений у thinking-моделей теперь свойство
    # записи роли на шлюзе (`reasoning_effort`), а не забота потребителя.

    started = time.monotonic()
    try:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {key}"},
        )
        waiting = TIMEOUT_SECONDS if timeout is None else min(TIMEOUT_SECONDS, timeout)
        with urllib.request.urlopen(request, timeout=waiting) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (HTTPException, OSError, ValueError) as error:
        # В журнал — тип и роль, без текста задачи: он школьный, но всё же детский.
        log.warning("llm: роль %s, модель %s не ответила (%s)", role, model, type(error).__name__)
        # Исход настоящей операции — то, из чего экран «Система» узнаёт,
        # работает ли функция. Опрашивать модель по расписанию нельзя: это
        # секунды ожидания и загрузка модели без повода.
        note_role(conn, role, ok=False, moment=now())
        raise LLMUnavailable("помощник сейчас не отвечает") from error

    try:
        if not isinstance(body, dict) or not isinstance(body.get("usage"), dict):
            raise ValueError("usage")
        usage = body["usage"]
        tokens_in, tokens_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if any(type(value) is not int or not 0 <= value <= 1_000_000_000 for value in (tokens_in, tokens_out)):
            raise ValueError("tokens")
    except ValueError as error:
        conn.execute(
            "INSERT INTO llm_unaccounted (role, created_at) VALUES (?, ?)",
            (role, now().isoformat()),
        )
        conn.commit()
        note_role(conn, role, ok=False, moment=now())
        log.warning("llm: роль %s вернула непроверяемый расход", role)
        raise LLMUnavailable("помощник сейчас не отвечает; расход вызова неизвестен") from error
    cost = (tokens_in * price[0] + tokens_out * price[1]) / 1_000_000
    _record(conn, model, tokens_in, tokens_out, cost)
    choices = body.get("choices")
    message = choices[0].get("message") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    text = content.strip() if isinstance(content, str) else ""
    if not text:
        # Расход пишется и здесь: модель ответила, токены посчитаны и оплачены —
        # то, что ответ оказался пустым, денег не возвращает. Прежний порядок
        # проверял текст до записи, и «запись КАЖДОГО вызова» была неправдой
        # ровно для тех вызовов, которые чаще всего и повторяют.
        log.warning("llm: роль %s вернула пустой ответ", role)
        note_role(conn, role, ok=False, moment=now())
        raise LLMUnavailable("помощник сейчас не отвечает")

    note_role(conn, role, ok=True, moment=now())
    log.info(
        "llm: роль %s, модель %s, %d+%d токенов, %.1f с",
        role, model, tokens_in, tokens_out, time.monotonic() - started,
    )
    return Reply(text=text, model=model, tokens_in=tokens_in, tokens_out=tokens_out, cost=cost)


def _image_mime(encoded: str) -> str:
    """Тип картинки по её первым байтам, а не по расширению файла.

    В data-URL тип обязателен, а сюда приходит уже base64 без имени файла.
    Ошибиться нельзя: PNG, объявленный как JPEG, модель просто не прочитает, и
    страница вернётся пустой — то есть отказ выглядел бы как «текста нет».
    Префиксы устойчивы: base64 кодирует по три байта в четыре символа, поэтому
    сигнатура файла всегда даёт одно и то же начало строки.
    """
    if encoded.startswith("iVBORw0"):      # \x89PNG
        return "image/png"
    if encoded.startswith("R0lGOD"):       # GIF8
        return "image/gif"
    if encoded.startswith("UklGR"):        # RIFF (webp)
        return "image/webp"
    return "image/jpeg"                    # /9j/ и всё прочее


def _with_images(messages: list[dict[str, str]], images: list[str] | None) -> list[dict]:
    """Картинки цепляются к последней реплике ребёнка.

    Формат — OpenAI (`content` списком частей с data-URL), а не прежний
    ollama'вский (`images` рядом с текстом): через шлюз идёт первый, и
    ollama'вский он бы молча отбросил вместе с картинкой.
    """
    if not images:
        return messages
    prepared = [dict(message) for message in messages]
    last = prepared[-1]
    parts: list[dict] = [{"type": "text", "text": last.get("content", "")}]
    for encoded in images:
        parts.append({"type": "image_url", "image_url": {
            "url": f"data:{_image_mime(encoded)};base64,{encoded}"}})
    last["content"] = parts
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
        (PROVIDER, model, tokens_in, tokens_out, cost, now().isoformat()),
    )
    conn.commit()
