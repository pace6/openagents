"""The calls to AI models: chat, image and audio.

Most providers have an API like OpenAI's, reached with the openai library; the others have a function of their
own here. Only the request that hands over the prompt goes through call_model. Asking for a task's status and
fetching a finished file do not.
"""

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

import httpx
import openai
from openai import AsyncOpenAI

from app.infrastructure.agent_runtimes.bot_call import (
    CONNECT_LIMIT, AnswerTimedOut, Callee, RetryRule, call_with_retry,
)

T = TypeVar("T")

# "custom-anthropic" = Anthropic wire format at a user-supplied base URL
# (relays, proxies, Anthropic-compatible gateways). Not in the PROVIDERS
# catalog (services/cloud_providers.py) on purpose: it's a Model-access
# credential kind, not a cloud-agent provider card. Dispatch treats it exactly
# like "anthropic".
ANTHROPIC_COMPAT = "custom-anthropic"


@dataclass(frozen=True)
class ModelEndpoint:
    """A model and where it is reached; `base_url` is None for the provider's own address."""
    provider: str
    model: str
    api_key: str
    base_url: str | None


class ModelAnswerTimedOut(AnswerTimedOut):
    """An AI model was sent the prompt and did not answer in time."""


async def complete_chat(endpoint: ModelEndpoint, messages: list[dict], system_prompt: str | None,
                        max_tokens: int | None, bot: str | None, rule: RetryRule) -> str:
    """The text a chat model answers with."""
    if endpoint.provider in ("anthropic", ANTHROPIC_COMPAT):
        return await _anthropic_chat(endpoint, messages, system_prompt, max_tokens, bot, rule)
    if endpoint.provider == "perplexity":
        return await _perplexity_chat(endpoint, messages, system_prompt, max_tokens, bot, rule)
    if endpoint.provider == "manus":
        return await _manus_chat(endpoint, messages, system_prompt, bot, rule)
    request = _chat_request(endpoint, messages, system_prompt, max_tokens)
    message = (await _openai_chat(endpoint, request, bot, rule)).choices[0].message
    return message.content or getattr(message, "reasoning", None) or ""


async def complete_chat_with_tools(endpoint: ModelEndpoint, messages: list[dict], tools: list[dict] | None,
                                   system_prompt: str | None, max_tokens: int | None, bot: str | None,
                                   rule: RetryRule) -> dict:
    """The assistant message as a plain dict, with its tool calls and the choice's finish_reason."""
    request = _chat_request(endpoint, messages, system_prompt, max_tokens)
    if tools:
        request.update(tools=tools, tool_choice="auto")
    choice = (await _openai_chat(endpoint, request, bot, rule)).choices[0]
    result: dict = {"role": "assistant", "content": choice.message.content or "", "finish_reason": choice.finish_reason}
    tool_calls = getattr(choice.message, "tool_calls", None)
    if tool_calls:
        result["tool_calls"] = [
            {"id": call.id, "type": "function",
             "function": {"name": call.function.name, "arguments": call.function.arguments or "{}"}}
            for call in tool_calls
        ]
    return result


async def generate_image(endpoint: ModelEndpoint, prompt: str, bot: str | None, rule: RetryRule) -> tuple[bytes, str]:
    """The image's bytes and format."""
    if endpoint.provider == "stability":
        return await _stability_image(endpoint, prompt, bot, rule)
    if endpoint.provider == "replicate":
        return await _replicate_image(endpoint, prompt, bot, rule)
    if endpoint.provider == "fal":
        return await _fal_image(endpoint, prompt, bot, rule)
    return await _openai_image(endpoint, prompt, bot, rule)


async def generate_audio(endpoint: ModelEndpoint, text: str, bot: str | None, rule: RetryRule) -> tuple[bytes, str]:
    """The speech's bytes and format."""
    if endpoint.provider == "elevenlabs":
        return await _elevenlabs_speech(endpoint, text, bot, rule)
    raise ValueError(f"Audio generation not supported for provider: {endpoint.provider}")


async def call_model(attempt: Callable[[], Awaitable[T]], endpoint: ModelEndpoint, bot: str | None,
                     rule: RetryRule) -> T:
    """call_with_retry for an AI model."""
    try:
        return await call_with_retry(attempt, Callee(bot, endpoint.provider, endpoint.model), rule)
    except AnswerTimedOut as exc:
        raise ModelAnswerTimedOut from exc


# ---------------------------------------------------------------------------
# Providers with an API like OpenAI's
# ---------------------------------------------------------------------------

async def call_openai(request: Callable[[], Awaitable[T]]) -> T:
    """What `request` returns; an error of the openai library is raised as the httpx error behind it, which is
    what the retry sorts."""
    try:
        return await request()
    except openai.APIConnectionError as exc:  # its timeout error is one too
        error = exc.__cause__ if isinstance(exc.__cause__, httpx.HTTPError) else exc
    except openai.APIStatusError as exc:
        error = httpx.HTTPStatusError(exc.message, request=exc.request, response=exc.response)
    raise error


def _openai_client(endpoint: ModelEndpoint) -> AsyncOpenAI:
    # The library's own retries would send a prompt again after a timed-out wait.
    options: dict = {"api_key": endpoint.api_key, "timeout": _limits(120), "max_retries": 0}
    if endpoint.base_url:
        options["base_url"] = endpoint.base_url
    return AsyncOpenAI(**options)


async def _openai_chat(endpoint: ModelEndpoint, request: dict, bot: str | None, rule: RetryRule):
    client = _openai_client(endpoint)
    try:
        return await call_model(lambda: call_openai(lambda: client.chat.completions.create(**request)),
                                endpoint, bot, rule)
    finally:
        await client.close()


async def _openai_image(endpoint: ModelEndpoint, prompt: str, bot: str | None, rule: RetryRule) -> tuple[bytes, str]:
    request: dict = {"model": endpoint.model, "prompt": prompt, "n": 1}
    if endpoint.provider == "sensenova":
        request["size"] = "2048x2048"
    elif endpoint.model == "dall-e-3":
        request.update(size="1024x1024", response_format="b64_json")
    elif endpoint.model == "gpt-image-1":
        request["size"] = "1024x1024"

    client = _openai_client(endpoint)
    try:
        response = await call_model(lambda: call_openai(lambda: client.images.generate(**request)),
                                    endpoint, bot, rule)
    finally:
        await client.close()

    if not response.data:
        raise ValueError(f"Image API returned empty result for prompt: {prompt[:60]}")
    image = response.data[0]
    if getattr(image, "b64_json", None):
        return base64.b64decode(image.b64_json), "png"
    if getattr(image, "url", None):
        async with httpx.AsyncClient(timeout=60) as http:
            return await _download(http, image.url), "png"
    raise ValueError("No image data in response")


def _chat_request(endpoint: ModelEndpoint, messages: list[dict], system_prompt: str | None,
                  max_tokens: int | None) -> dict:
    system = [{"role": "system", "content": system_prompt}] if system_prompt else []
    request: dict = {"model": endpoint.model, "messages": system + list(messages)}
    if max_tokens:
        request["max_tokens"] = max_tokens
    return request


# ---------------------------------------------------------------------------
# Providers with an API of their own
# ---------------------------------------------------------------------------

def _limits(seconds: float) -> httpx.Timeout:
    return httpx.Timeout(seconds, connect=CONNECT_LIMIT)


async def _post(http: httpx.AsyncClient, url: str, **request) -> httpx.Response:
    response = await http.post(url, **request)
    response.raise_for_status()
    return response


async def _download(http: httpx.AsyncClient, url: str) -> bytes:
    response = await http.get(url)
    response.raise_for_status()
    return response.content


def _bearer(endpoint: ModelEndpoint) -> dict:
    return {"Authorization": f"Bearer {endpoint.api_key}", "Content-Type": "application/json"}


def anthropic_endpoint(base_url: str | None) -> str:
    """Messages endpoint for the native API or an Anthropic-compatible relay.

    Relays are configured with their base (e.g. https://relay.example/v1);
    tolerate a base given with or without the trailing /v1.
    """
    base = (base_url or "https://api.anthropic.com/v1").rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    return f"{base}/messages"


def anthropic_headers(api_key: str, base_url: str | None) -> dict:
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    if base_url:
        # Anthropic-compatible relays commonly authenticate with a Bearer
        # token instead of x-api-key — send both so either style works.
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


async def _anthropic_chat(endpoint: ModelEndpoint, messages: list[dict], system_prompt: str | None,
                          max_tokens: int | None, bot: str | None, rule: RetryRule) -> str:
    # A rolling history window can start with an assistant message, which
    # the Anthropic API rejects (the first message must have role "user").
    api_messages = list(messages)
    while api_messages and api_messages[0].get("role") != "user":
        api_messages.pop(0)
    body: dict = {"model": endpoint.model, "messages": api_messages, "max_tokens": max_tokens or 4096}
    if system_prompt:
        body["system"] = system_prompt

    url = anthropic_endpoint(endpoint.base_url)
    headers = anthropic_headers(endpoint.api_key, endpoint.base_url)
    async with httpx.AsyncClient(timeout=_limits(120)) as http:
        response = await call_model(lambda: _post(http, url, headers=headers, json=body), endpoint, bot, rule)
    return "".join(block.get("text", "") for block in response.json().get("content", []) if block.get("type") == "text")


async def _perplexity_chat(endpoint: ModelEndpoint, messages: list[dict], system_prompt: str | None,
                           max_tokens: int | None, bot: str | None, rule: RetryRule) -> str:
    body = _chat_request(endpoint, messages, system_prompt, max_tokens)
    async with httpx.AsyncClient(timeout=_limits(120)) as http:
        response = await call_model(
            lambda: _post(http, "https://api.perplexity.ai/chat/completions", headers=_bearer(endpoint), json=body),
            endpoint, bot, rule)
    data = response.json()
    content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    citations = data.get("citations", [])
    if citations:
        content += "\n\n**Sources:**\n" + "\n".join(f"- {c}" for c in citations[:5])
    return content


async def _manus_chat(endpoint: ModelEndpoint, messages: list[dict], system_prompt: str | None, bot: str | None,
                      rule: RetryRule) -> str:
    """Creates a Manus task and follows it to its end."""
    prompt = messages[-1].get("content", "") if messages else ""
    if system_prompt:
        prompt = f"{system_prompt}\n\n{prompt}"
    async with httpx.AsyncClient(timeout=_limits(300)) as http:
        response = await call_model(
            lambda: _post(http, "https://api.manus.im/v2/tasks", headers=_bearer(endpoint), json={"prompt": prompt}),
            endpoint, bot, rule)
        task = response.json()
        task_id = task.get("task_id") or task.get("id")
        if not task_id:
            return task.get("result", {}).get("text", str(task))
        return await _follow_manus_task(http, endpoint, task_id)


async def _follow_manus_task(http: httpx.AsyncClient, endpoint: ModelEndpoint, task_id: str) -> str:
    for _ in range(90):
        await asyncio.sleep(5)
        response = await http.get(f"https://api.manus.im/v2/tasks/{task_id}", headers=_bearer(endpoint))
        response.raise_for_status()
        data = response.json()
        status = data.get("status", "")
        if status in ("completed", "done", "finished"):
            result = data.get("result", {})
            return result.get("text", "") or result.get("content", "") or str(result)
        if status in ("failed", "error", "cancelled"):
            return f"[Manus task {status}]: {data.get('error', 'Unknown error')}"
    return "[Manus task timed out after 7.5 minutes]"


async def _stability_image(endpoint: ModelEndpoint, prompt: str, bot: str | None,
                           rule: RetryRule) -> tuple[bytes, str]:
    model = endpoint.model
    kind = model.replace("stable-image-", "") if model.startswith("stable-image") else "sd3"
    url = f"https://api.stability.ai/v2beta/stable-image/generate/{kind}"
    headers = {"Authorization": f"Bearer {endpoint.api_key}", "Accept": "image/*"}
    form = {"prompt": prompt, "model": model, "output_format": "png"}
    async with httpx.AsyncClient(timeout=_limits(120)) as http:
        response = await call_model(lambda: _post(http, url, headers=headers, data=form), endpoint, bot, rule)
    return response.content, "png"


async def _replicate_image(endpoint: ModelEndpoint, prompt: str, bot: str | None,
                           rule: RetryRule) -> tuple[bytes, str]:
    """Creates a Replicate prediction, follows it to its end and fetches the image."""
    predictions = "https://api.replicate.com/v1/predictions"
    body = {"model": endpoint.model, "input": {"prompt": prompt}}
    async with httpx.AsyncClient(timeout=_limits(300)) as http:
        response = await call_model(lambda: _post(http, predictions, headers=_bearer(endpoint), json=body),
                                    endpoint, bot, rule)
        prediction = response.json()
        poll_url = prediction.get("urls", {}).get("get", f"{predictions}/{prediction['id']}")
        return await _download(http, await _follow_prediction(http, endpoint, poll_url)), "png"


async def _follow_prediction(http: httpx.AsyncClient, endpoint: ModelEndpoint, poll_url: str) -> str:
    """The URL of a finished prediction's image."""
    for _ in range(60):
        await asyncio.sleep(2)
        response = await http.get(poll_url, headers=_bearer(endpoint))
        response.raise_for_status()
        data = response.json()
        if data["status"] == "succeeded":
            output = data.get("output")
            return output[0] if isinstance(output, list) else output
        if data["status"] == "failed":
            raise ValueError(f"Replicate prediction failed: {data.get('error')}")
    raise ValueError("Replicate prediction timed out")


async def _fal_image(endpoint: ModelEndpoint, prompt: str, bot: str | None, rule: RetryRule) -> tuple[bytes, str]:
    headers = {"Authorization": f"Key {endpoint.api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=_limits(120)) as http:
        response = await call_model(
            lambda: _post(http, f"https://fal.run/{endpoint.model}", headers=headers, json={"prompt": prompt}),
            endpoint, bot, rule)
        images = response.json().get("images", [])
        if not images:
            raise ValueError("No images in fal.ai response")
        return await _download(http, images[0].get("url", "")), "png"


async def _elevenlabs_speech(endpoint: ModelEndpoint, text: str, bot: str | None,
                             rule: RetryRule) -> tuple[bytes, str]:
    url = "https://api.elevenlabs.io/v1/text-to-speech/21m00Tcm4TlvDq8ikWAM"
    headers = {"xi-api-key": endpoint.api_key, "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=_limits(60)) as http:
        response = await call_model(
            lambda: _post(http, url, headers=headers, json={"text": text, "model_id": endpoint.model}),
            endpoint, bot, rule)
    return response.content, "mp3"
