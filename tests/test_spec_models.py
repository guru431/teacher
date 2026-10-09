"""Модели и роли должны существовать там, где их собираются вызывать.

Спецификация называла основной моделью `gemini-3.5-flash`, которой в каталоге
нет, — то есть первый же вызов вернул бы ошибку, а проектная wiki при этом
сообщала, что проблема закрыта. Проверять это должен запрос к каталогу, а не
память. Само приложение с 2026-09-18 называет шлюзу роль, а не модель, и его
каталог — список ролей, выданных ключу teacher. Сетевой тест, поэтому
`integration` и вне быстрого набора:

    pytest -m integration tests/test_spec_models.py
"""

import json
import os
import re
import urllib.request
from pathlib import Path

import pytest

from app.llm import GATEWAY_URL, PRICES, ROLES
from tests.conftest import gateway_key

SPEC = (
    Path(__file__).resolve().parent.parent
    / "docs/superpowers/specs/2026-08-19-teacher-homework-assistant-design.md"
)
CATALOGUE = "https://ai-gateway.helicone.ai/v1/models"

pytestmark = pytest.mark.integration


def _spec_model_ids() -> set[str]:
    return set(re.findall(r"`(gemini-[a-z0-9.\-]+)`", SPEC.read_text(encoding="utf-8")))


def test_every_role_the_app_calls_is_granted_to_its_key():
    """Роли — тоже идентификаторы, и тоже врут при опечатке.

    До 2026-10-09 здесь сверялись теги Ollama из спецификации со списком на
    storage-host: `qwen3-vl:8b` и `qwen3-vl:8b-instruct` — разные теги, и в
    спецификации какое-то время стояли оба. Ollama на storage-host выведена, веса
    стоят на model-host за шлюзом, а тег модели приложение не называет вовсе.
    `/v1/models` шлюза отдаёт ровно роли, выданные ключу: роль, которой там нет,
    — отказ на первом же вызове. Шлюз не ответил — тест красный, а не skip:
    прежняя проверка пропускалась при недоступной Ollama и так и умерла молча.
    """
    key = gateway_key()
    if not key:
        pytest.skip("нет GATEWAY_KEY_TEACHER ни в окружении, ни в vault")

    request = urllib.request.Request(
        GATEWAY_URL.removesuffix("/chat/completions") + "/models",
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.load(response)
    granted = {item["id"] for item in payload["data"]}

    called = set(ROLES.values())
    assert called <= granted, f"ключу teacher не выдано: {sorted(called - granted)}"


def test_prices_match_the_gateway():
    """Дневной предел считается по `PRICES`, бюджет ключа — по цене роли на шлюзе.

    Разойтись им легко: цена правится в model-gateway, а не здесь. 2026-09-20 шлюз
    поднял `chat` с 0.07/0.22 до 0.15/0.50 за миллион, и предел в доллар
    пропускал больше двух долларов в день — заметить это было нечем.
    """
    key = gateway_key()
    if not key:
        pytest.skip("нет GATEWAY_KEY_TEACHER ни в окружении, ни в vault")

    request = urllib.request.Request(
        GATEWAY_URL.removesuffix("/chat/completions") + "/model/info",
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.load(response)
    gateway = {
        item["model_name"]: (
            item["model_info"]["input_cost_per_token"] * 1_000_000,
            item["model_info"]["output_cost_per_token"] * 1_000_000,
        )
        for item in payload["data"]
    }

    for role, price in PRICES.items():
        assert gateway.get(role) == pytest.approx(price), f"цена роли {role} разошлась со шлюзом"


def test_every_gemini_id_in_the_spec_exists_in_the_gateway():
    key = os.environ.get("HELICONE_GATEWAY_KEY")
    if not key:
        pytest.skip("нет HELICONE_GATEWAY_KEY — проверять каталог нечем")

    # User-Agent обязателен: со стандартным «Python-urllib» шлюз отвечает 403,
    # хотя тот же запрос curl'ом проходит.
    request = urllib.request.Request(
        CATALOGUE,
        headers={"Authorization": f"Bearer {key}", "User-Agent": "teacher-spec-check"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    available = {item["id"] for item in payload.get("data", payload)}

    named = _spec_model_ids()
    assert named, "в спецификации не нашлось ни одного id — сломался разбор таблицы"
    assert named <= available, f"в каталоге нет: {sorted(named - available)}"
