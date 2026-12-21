"""Сетевые проверки ролей и тарифов настроенного шлюза."""

import json
import urllib.request

import pytest

from app.llm import PRICES, ROLES, gateway_base_url
from tests.conftest import gateway_key

pytestmark = pytest.mark.integration


def test_every_role_the_app_calls_is_granted_to_its_key():
    """Шлюз должен выдавать все используемые приложением роли."""
    key = gateway_key()
    if not key:
        pytest.skip("нет GATEWAY_KEY_TEACHER в окружении")

    request = urllib.request.Request(
        gateway_base_url() + "/models",
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.load(response)
    granted = {item["id"] for item in payload["data"]}

    called = set(ROLES.values())
    assert called <= granted, f"ключу teacher не выдано: {sorted(called - granted)}"


def test_prices_match_the_gateway():
    """Оценка расхода учитывает самый дорогой тариф, в том числе резервный."""
    key = gateway_key()
    if not key:
        pytest.skip("нет GATEWAY_KEY_TEACHER в окружении")

    request = urllib.request.Request(
        gateway_base_url() + "/model/info",
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.load(response)

    for role in sorted(set(ROLES.values())):
        deployments = [item["model_info"] for item in payload["data"] if item["model_name"] == role]
        assert deployments, f"шлюз не вернул развёртывания роли {role}"
        price = (
            max(info["input_cost_per_token"] for info in deployments) * 1_000_000,
            max(info["output_cost_per_token"] for info in deployments) * 1_000_000,
        )
        assert PRICES.get(role) == pytest.approx(price), f"цена роли {role} разошлась со шлюзом"
