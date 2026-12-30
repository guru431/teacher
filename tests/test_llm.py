"""Роутер моделей: чей расход записан и под чьим именем.

Единственная строка учёта — `llm_usage`, и по ней родитель и дашборд узнаю́т,
сколько стоил день. Поэтому проверяется не «ответ пришёл», а то, что в записи
стоит тот, кто реально считал токены.
"""

import json
from http.client import IncompleteRead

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
    monkeypatch.setenv("LLM_GATEWAY_URL", "http://teacher-gateway.invalid/v1")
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


def test_truncated_reply_is_paid_but_cannot_be_used(conn_factory, gateway, monkeypatch):
    from app import llm

    answer = _Answer({
        "choices": [{"message": {"content": "15"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 1},
    })
    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda *args, **kwargs: answer)
    with conn_factory() as conn:
        with pytest.raises(llm.LLMUnavailable, match="закончить ответ"):
            llm.ask(conn, "solver", [])
        assert conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == 1


def test_incomplete_stream_becomes_a_clear_failure_without_retrying(conn_factory, gateway, monkeypatch):
    from app import llm

    def incomplete():
        raise IncompleteRead(b'{"choices":', 50)

    reply = _Answer({})
    monkeypatch.setattr(reply, "read", incomplete)
    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda *args, **kwargs: reply)
    with conn_factory() as conn:
        with pytest.raises(llm.LLMUnavailable, match="помощник сейчас не отвечает"):
            llm.ask(conn, "dialog", [])
        assert conn.execute("SELECT ok FROM feature_state WHERE name = 'hints'").fetchone()[0] == 0


def test_garbled_answer_means_the_model_is_unavailable(conn_factory, monkeypatch):
    """Ответ шлюза не в UTF-8 давал 500 вместо «помощник сейчас не отвечает».

    `UnicodeDecodeError` — не `OSError` и не `JSONDecodeError`, и в перехват он
    не попадал: ребёнок видел ошибку сервера, а «Система» не узнавала о сбое.
    """
    from app import llm

    garbled = _Answer({})
    garbled._body = b'{"choices": "\xff\xfe"}'
    monkeypatch.setenv(llm.KEY_ENV, "ключ-для-теста")
    monkeypatch.setenv("LLM_GATEWAY_URL", "http://teacher-gateway.invalid/v1")
    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda request, timeout=None: garbled)

    with conn_factory() as conn:
        with pytest.raises(llm.LLMUnavailable):
            llm.ask(conn, "dialog", [{"role": "user", "content": "Задача про яблоки"}])
        noted = conn.execute("SELECT name, ok FROM feature_state").fetchall()

    assert [(row["name"], row["ok"]) for row in noted] == [("hints", 0)]


@pytest.mark.parametrize("body", [[], {"usage": []}, {"usage": {"prompt_tokens": -1, "completion_tokens": 2}},
    {"usage": {"prompt_tokens": "many", "completion_tokens": 2}},
    {"usage": {"prompt_tokens": 1, "completion_tokens": 2}, "choices": [None]},
    {"usage": {"prompt_tokens": 1, "completion_tokens": 2}, "choices": [{"message": {"content": ["text"]}}]},
])
def test_gateway_contract_failure_is_recorded_without_a_500(conn_factory, monkeypatch, body):
    from app import llm
    monkeypatch.setenv(llm.KEY_ENV, "test-key")
    monkeypatch.setenv("LLM_GATEWAY_URL", "http://teacher-gateway.invalid/v1")
    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda *a, **k: _Answer(body))
    with conn_factory() as conn:
        with pytest.raises(llm.LLMUnavailable):
            llm.ask(conn, "dialog", [{"role": "user", "content": "Задача"}])
        assert conn.execute("SELECT ok FROM feature_state WHERE name = 'hints'").fetchone()[0] == 0
        known = isinstance(body, dict) and isinstance(body.get("usage"), dict) and body["usage"].get("prompt_tokens") == 1
        assert conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == int(known)
        assert conn.execute("SELECT COUNT(*) FROM llm_unaccounted").fetchone()[0] == int(not known)
        if not known:
            with pytest.raises(llm.LLMUnavailable, match="бюджет закрыт"):
                llm.ask(conn, "dialog", [{"role": "user", "content": "Повтор"}])


@pytest.mark.parametrize(("zone", "stamp"), [("Europe/Moscow", "2026-11-05T22:00:00+00:00"), ("America/New_York", "2026-11-07T02:00:00+00:00")])
def test_spending_uses_both_boundaries_of_the_local_day(conn_factory, monkeypatch, zone, stamp):
    from app.llm import spent_today
    monkeypatch.setenv("TEACHER_TZ", zone)
    with conn_factory() as conn:
        conn.execute("INSERT INTO llm_usage (provider, model, cost_estimate, created_at) VALUES ('gateway', 'chat', 0.9, ?)", (stamp,))
        conn.commit()
        assert spent_today(conn, "2026-11-06") == pytest.approx(0.9)
        assert spent_today(conn, "2026-11-05") == 0
        assert spent_today(conn, "2026-11-07") == 0
