"""Роутер моделей: чей расход записан и под чьим именем.

Единственная строка учёта — `llm_usage`, и по ней родитель и дашборд узнаю́т,
сколько стоил день. Поэтому проверяется не «ответ пришёл», а то, что в записи
стоит тот, кто реально считал токены.
"""

import json

import pytest


class _Answer:
    """Ответ шлюза. Ровно то, что читает `ask`: тело один раз и целиком."""

    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def gateway(monkeypatch):
    """Шлюз, отвечающий без сети. Возвращает список отправленных запросов."""
    from app import llm

    sent = []

    def fake_urlopen(request, timeout=None):
        sent.append(request)
        return _Answer(
            {
                "choices": [{"message": {"content": "Что известно в задаче?"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
            }
        )

    monkeypatch.setenv(llm.KEY_ENV, "ключ-для-теста")
    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    return sent


def test_spending_is_recorded_against_the_provider_that_counted_it(conn_factory, gateway):
    """В учёте — шлюз, а не «ollama».

    Пока модуль ходил в Ollama напрямую, провайдер был записан верно. После
    перехода на шлюз (2026-09-18) имя осталось прежним, и учёт врал: облачные
    токены с ненулевой ценой числились локальной моделью, так что ни отчёт, ни
    дашборд не отличили бы платный вызов от бесплатного.
    """
    from app.llm import PROVIDER, ask

    with conn_factory() as conn:
        reply = ask(conn, "dialog", [{"role": "user", "content": "Задача про яблоки"}])
        row = conn.execute(
            "SELECT provider, model, tokens_in, tokens_out, cost_estimate FROM llm_usage"
        ).fetchone()

    assert PROVIDER == "gateway"
    assert row["provider"] == PROVIDER
    assert (row["tokens_in"], row["tokens_out"]) == (1000, 500)
    assert row["cost_estimate"] == pytest.approx(reply.cost)
    assert row["cost_estimate"] > 0, "цена роли известна — расход не нулевой"


def test_garbled_answer_means_the_model_is_unavailable(conn_factory, monkeypatch):
    """Ответ шлюза не в UTF-8 давал 500 вместо «помощник сейчас не отвечает».

    `UnicodeDecodeError` — не `OSError` и не `JSONDecodeError`, и в перехват он
    не попадал: ребёнок видел ошибку сервера, а «Система» не узнавала о сбое.
    """
    from app import llm

    garbled = _Answer({})
    garbled._body = b'{"choices": "\xff\xfe"}'
    monkeypatch.setenv(llm.KEY_ENV, "ключ-для-теста")
    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda request, timeout=None: garbled)

    with conn_factory() as conn:
        with pytest.raises(llm.LLMUnavailable):
            llm.ask(conn, "dialog", [{"role": "user", "content": "Задача про яблоки"}])
        noted = conn.execute("SELECT name, ok FROM feature_state").fetchall()

    assert [(row["name"], row["ok"]) for row in noted] == [("hints", 0)]
