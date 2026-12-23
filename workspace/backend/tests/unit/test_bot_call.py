"""The retry of the outside calls: when a call is made again, after how long, and what comes out of it
(infrastructure/agent_runtimes/bot_call.py)."""

import asyncio
import logging

import httpx
import pytest

from app.infrastructure.agent_runtimes import bot_call
from app.infrastructure.agent_runtimes.bot_call import (
    BOT_RULE, ONE_TRY, RATE_LIMITED_RULE, Answered, AnswerTimedOut, Callee, NotSent, Refused, RetryRule, TimedOut,
    Unclear, call_with_retry, compute_wait, try_once,
)

CALLEE = Callee("pixa", "openai", "m-1")
NOT_SENT = [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.PoolTimeout("busy")]
UNCLEAR = [httpx.WriteTimeout("slow"), httpx.WriteError("cut"), httpx.ReadError("cut"),
           httpx.RemoteProtocolError("cut")]


def _refusal(status):
    request = httpx.Request("POST", "https://bot.test/secret-path", content=b"message text")
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=httpx.Response(status, request=request))


def _name(problem):
    return str(problem.response.status_code) if isinstance(problem, httpx.HTTPStatusError) else type(problem).__name__


@pytest.fixture
def waits(monkeypatch):
    waited = []

    async def sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(bot_call.asyncio, "sleep", sleep)
    monkeypatch.setattr(bot_call.random, "uniform", lambda low, _high: low)
    return waited


def _attempts(results):
    """An attempt that ends in each of `results` in turn, and the results it has not reached."""
    left = list(results)

    async def attempt():
        result = left.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    return attempt, left


@pytest.mark.parametrize("problem, kind", [
    (_refusal(503), Refused), (_refusal(400), Refused),
    *((problem, NotSent) for problem in NOT_SENT),
    (httpx.ReadTimeout("slow"), TimedOut),
    *((problem, Unclear) for problem in UNCLEAR),
], ids=lambda value: _name(value) if isinstance(value, Exception) else "")
def test_a_try_is_sorted_by_what_it_raised(problem, kind):
    attempt, _ = _attempts([problem])
    assert asyncio.run(try_once(attempt)) == kind(problem)


def test_a_try_that_returns_answered_and_another_error_passes_through():
    attempt, _ = _attempts(["ok", ValueError("not from httpx")])
    assert asyncio.run(try_once(attempt)) == Answered("ok")
    with pytest.raises(ValueError):
        asyncio.run(try_once(attempt))


@pytest.mark.parametrize("problem", [*NOT_SENT, _refusal(503)], ids=_name)
def test_a_call_the_other_side_cannot_have_taken_is_made_up_to_three_times_more(waits, problem):
    attempt, left = _attempts([problem, problem, problem, "ok", "spare"])
    assert asyncio.run(call_with_retry(attempt, CALLEE, BOT_RULE)) == "ok"
    assert left == ["spare"] and waits == [1, 2, 4]


@pytest.mark.parametrize("problem", [*NOT_SENT, _refusal(503)], ids=_name)
def test_the_error_of_the_last_try_comes_out_when_every_try_failed(waits, problem):
    attempt, left = _attempts([problem] * 5)
    with pytest.raises(type(problem)) as raised:
        asyncio.run(call_with_retry(attempt, CALLEE, BOT_RULE))
    assert raised.value is problem
    assert len(left) == 1 and waits == [1, 2, 4]


@pytest.mark.parametrize("rule", [BOT_RULE, RATE_LIMITED_RULE], ids=["bot", "rate-limited"])
def test_a_timed_out_wait_is_never_tried_again(waits, rule):
    attempt, left = _attempts([httpx.ReadTimeout("slow"), "ok"])
    with pytest.raises(AnswerTimedOut):
        asyncio.run(call_with_retry(attempt, CALLEE, rule))
    assert left == ["ok"] and waits == []


@pytest.mark.parametrize("problem", [*UNCLEAR, *map(_refusal, (302, 400, 429, 500, 502, 504))], ids=_name)
def test_anything_else_is_not_tried_again(waits, problem):
    attempt, left = _attempts([problem, "ok"])
    with pytest.raises(type(problem)):
        asyncio.run(call_with_retry(attempt, CALLEE, BOT_RULE))
    assert left == ["ok"] and waits == []


def test_a_429_is_tried_again_under_the_rate_limited_rule_and_each_one_is_logged(waits, caplog):
    attempt, _ = _attempts([_refusal(429), _refusal(503), _refusal(429), "ok"])
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(call_with_retry(attempt, CALLEE, RATE_LIMITED_RULE)) == "ok"
    assert waits == [1, 2, 4]
    assert [record.getMessage() for record in caplog.records] == [
        "bot_call: HTTP 429 for bot pixa from openai, model m-1, on try 1",
        "bot_call: HTTP 429 for bot pixa from openai, model m-1, on try 3",
    ]


def test_a_429_that_is_not_tried_again_is_logged_too(waits, caplog):
    attempt, _ = _attempts([_refusal(429)])
    with caplog.at_level(logging.WARNING), pytest.raises(httpx.HTTPStatusError):
        asyncio.run(call_with_retry(attempt, Callee(None, "grokbot", None), BOT_RULE))
    assert [record.getMessage() for record in caplog.records] == [
        "bot_call: HTTP 429 for bot - from grokbot, model -, on try 1"]


@pytest.mark.parametrize("problem", [NOT_SENT[0], _refusal(503), _refusal(429)], ids=_name)
def test_a_setup_test_makes_one_try(waits, problem):
    attempt, left = _attempts([problem, "ok"])
    with pytest.raises(type(problem)):
        asyncio.run(call_with_retry(attempt, CALLEE, ONE_TRY))
    assert left == ["ok"] and waits == []


def test_a_wait_doubles_up_to_the_cap_and_grows_by_at_most_the_jitter(monkeypatch):
    rule = RetryRule(retries=9, base=1.0, cap=8.0, jitter=0.25, statuses=frozenset())
    asked = []
    monkeypatch.setattr(bot_call.random, "uniform", lambda low, high: asked.append((low, high)) or high)
    assert [compute_wait(retry, rule) for retry in range(5)] == [1.25, 2.5, 5, 10, 10]
    assert set(asked) == {(1, 1.25)}
