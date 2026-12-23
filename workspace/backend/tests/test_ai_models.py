"""The calls to AI models (infrastructure/agent_runtimes/ai_models.py) through services/cloud_providers.py: when a
prompt is handed over again."""

import asyncio
import logging
from types import SimpleNamespace

import httpx
import pytest

from app.business.hosted_run import HostedConfig, HostedItem, NoAnswer
from app.config import config
from app.infrastructure.agent_runtimes import ai_models, bot_call
from app.infrastructure.agent_runtimes.ai_models import ModelAnswerTimedOut
from app.infrastructure.agent_runtimes.hosted_runners import CloudRunners
from app.infrastructure.postgres.conversations import open_read_scope
from app.services import cloud_agent, cloud_providers, model_probe, yumi

KEY = "sk-secret"
PROMPT = "What is due?"
BOTH_ROUTES = pytest.mark.parametrize("provider", ["openai", "anthropic"], ids=["openai-library", "direct-call"])


@pytest.fixture
def provider_api(monkeypatch):
    """The provider's API, answering each request with the next of `answers`: a status, a body or an httpx error."""
    api = SimpleNamespace(answers=[], requests=[])

    def receive(request):
        api.requests.append(request)
        answer = api.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, json={"error": {"message": "no"}})
        return httpx.Response(200, json=answer)

    class Client(httpx.AsyncClient):  # the openai library checks the type of the client it is given
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(receive), **kwargs)

    make_openai = ai_models.AsyncOpenAI
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(ai_models, "AsyncOpenAI", lambda **kwargs: make_openai(http_client=Client(), **kwargs))
    monkeypatch.setattr(bot_call, "compute_wait", lambda retry, rule: 0)
    return api


def _said(provider, text):
    """The body of a chat answer in the provider's format."""
    if provider == "anthropic":
        return {"content": [{"type": "text", "text": text}]}
    return _choice({"role": "assistant", "content": text}, "stop")


def _choice(message, finish_reason):
    return {"id": "c", "object": "chat.completion", "created": 1, "model": "m",
            "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}]}


def _ask(provider, **options):
    return asyncio.run(cloud_providers.chat_completion(KEY, provider, "m-1", [{"role": "user", "content": PROMPT}],
                                                       **options))


@BOTH_ROUTES
@pytest.mark.parametrize("problem", [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), 429, 503],
                         ids=["refused", "connect-timeout", "429", "503"])
def test_a_prompt_the_model_cannot_have_taken_is_handed_over_again(provider_api, provider, problem):
    provider_api.answers = [problem, problem, problem, _said(provider, "Two invoices.")]
    assert _ask(provider) == "Two invoices."
    assert len(provider_api.requests) == 4


@BOTH_ROUTES
def test_after_three_retries_the_last_error_is_raised(provider_api, provider):
    provider_api.answers = [503] * 5
    with pytest.raises(httpx.HTTPStatusError):
        _ask(provider)
    assert len(provider_api.requests) == 4


@BOTH_ROUTES
@pytest.mark.parametrize("problem, error", [
    (httpx.ReadTimeout("slow"), ModelAnswerTimedOut), (500, httpx.HTTPStatusError), (401, httpx.HTTPStatusError),
    (httpx.ReadError("cut"), httpx.ReadError),
], ids=["no-answer", "500", "401", "cut-off"])
def test_a_prompt_the_model_may_have_taken_is_handed_over_once(provider_api, provider, problem, error):
    provider_api.answers = [problem] * 2
    with pytest.raises(error):
        _ask(provider)
    assert len(provider_api.requests) == 1


@BOTH_ROUTES
def test_each_429_is_logged_without_the_key_or_the_prompt(provider_api, provider, caplog):
    provider_api.answers = [429, 429, _said(provider, "ok")]
    with caplog.at_level(logging.WARNING, logger=bot_call.__name__):
        _ask(provider, bot="pixa")
    lines = [r.getMessage() for r in caplog.records if r.name == bot_call.__name__]
    assert len(lines) == 2
    assert all("429" in line and "pixa" in line and provider in line and "m-1" in line for line in lines)
    assert KEY not in caplog.text and PROMPT not in caplog.text


def test_images_and_audio_are_asked_for_again_too(provider_api):
    provider_api.answers = [503, {"images": [{"url": "https://img.test/1.png"}]}, {"the": "picture"}]
    image, kind = asyncio.run(cloud_providers.image_generation(KEY, "fal", "flux", "a cat"))
    assert kind == "png" and b"picture" in image
    assert [r.method for r in provider_api.requests] == ["POST", "POST", "GET"]

    provider_api.requests.clear()
    provider_api.answers = [429, {"the": "speech"}]
    audio, kind = asyncio.run(cloud_providers.audio_generation(KEY, "elevenlabs", "v2", "hello"))
    assert kind == "mp3" and b"speech" in audio
    assert len(provider_api.requests) == 2


@pytest.mark.parametrize("problem", [503, httpx.ConnectError("refused")], ids=["503", "no-connection"])
def test_the_key_check_tries_once(provider_api, problem):
    provider_api.answers = [problem] * 2
    result = asyncio.run(model_probe.probe("openai", KEY, None, "m-1"))
    assert result["ok"] is False and result["error"]
    assert len(provider_api.requests) == 1


def _assistant_run(db, workspace, monkeypatch):
    """Yumi on a message, her tools counted -> (the run's outcome, the tools she ran)."""
    ran = []

    async def nothing(*_a, **_k):
        return ""

    async def no_members(*_a, **_k):
        return []

    async def tool(_api, _agent, name, _args, **_k):
        ran.append(name)
        return {"ok": True}

    async def started(_run_id):
        pass

    monkeypatch.setattr(config, "YUMI_MAX_TOOL_ITERATIONS", 4)
    monkeypatch.setattr(yumi, "resolve_model", lambda _cfg: "m-1")
    monkeypatch.setattr(yumi, "resolve_credentials", lambda _cfg: (KEY, None))
    monkeypatch.setattr(yumi, "workspace_state_summary", nothing)
    monkeypatch.setattr(yumi, "thread_context", nothing)
    monkeypatch.setattr(yumi, "workspace_member_names", no_members)
    monkeypatch.setattr(yumi, "build_tools", lambda: [])
    monkeypatch.setattr(yumi, "execute_tool", tool)
    runtime = SimpleNamespace(agent_name="yumi", category="assistant", provider="openai", model="m-1", api_key=KEY,
                              base_url=None, system_prompt="You keep the books.", max_tokens=None)
    trigger = {"id": "evt-1", "source": "human:user@example.com", "target": "openagents:yumi", "timestamp": 1_000,
               "payload": {"content": PROMPT}, "metadata": {"acting_for": "user@example.com"}}
    with open_read_scope(db, workspace["id"]):
        outcome = asyncio.run(CloudRunners().run(
            HostedConfig("yumi", "openai", "m-1", runtime), HostedItem(workspace["id"], trigger, 0), started,
            lambda: None))
    return outcome, ran


TOOL_CALL = _choice({"role": "assistant", "content": "", "tool_calls": [
    {"id": "c1", "type": "function", "function": {"name": "list_threads", "arguments": "{}"}}]}, "tool_calls")


def test_yumis_earlier_tool_steps_do_not_run_again(db, workspace, provider_api, monkeypatch):
    provider_api.answers = [TOOL_CALL, 503, httpx.ConnectError("refused"), _said("openai", "NO_REPLY")]
    _, ran = _assistant_run(db, workspace, monkeypatch)
    assert ran == ["list_threads"]
    assert len(provider_api.requests) == 4


def test_a_model_that_does_not_answer_in_time_ends_the_run_with_no_answer(db, workspace, provider_api, monkeypatch):
    provider_api.answers = [TOOL_CALL, httpx.ReadTimeout("slow"), _said("openai", "late")]
    outcome, ran = _assistant_run(db, workspace, monkeypatch)
    assert outcome == NoAnswer()
    assert ran == ["list_threads"]
    assert len(provider_api.requests) == 2
