# -*- coding: utf-8 -*-
"""
Cloud agent provider registry, and the calls to a provider's models: where the
provider is reached and with which key. The calls themselves are in
app/infrastructure/agent_runtimes/ai_models.py.
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

from app.infrastructure.agent_runtimes import ai_models
from app.infrastructure.agent_runtimes.ai_models import (
    ANTHROPIC_COMPAT, ModelEndpoint, anthropic_endpoint, anthropic_headers,
)
from app.infrastructure.agent_runtimes.bot_call import RATE_LIMITED_RULE, RetryRule

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Provider / model registry
# ---------------------------------------------------------------------------

@dataclass
class ModelInfo:
    id: str
    category: str   # "chat" or "image"
    label: str


@dataclass
class ProviderInfo:
    name: str
    label: str
    base_url: Optional[str]   # None = OpenAI default
    models: list[ModelInfo] = field(default_factory=list)
    # Optional picker copy: a one-line summary (en / zh) and where to get a key.
    description: Optional[str] = None
    description_zh: Optional[str] = None
    key_url: Optional[str] = None


# Built-in fallback catalog. The canonical, contributor-editable source is the
# repo-root /cloud_providers/*.json files (one provider per file) loaded by
# _load_providers_from_files() below — edit those, not this dict.
_BUILTIN_PROVIDERS: dict[str, ProviderInfo] = {
    # ── First-party: OpenAgents built-in assistant (Yumi) ─────────────
    # Server-held credentials (see config.YUMI_*). Users never enter a key for
    # this provider; the invocation path injects it. Points at the OpenAgents
    # inference gateway (OpenAI-compatible, supports tool calling).
    "openagents": ProviderInfo(
        name="openagents",
        label="OpenAgents",
        base_url="https://api-gateway.openagents.org/v1",
        models=[
            ModelInfo("deepseek-v4.1-flash", "chat", "Yumi (DeepSeek V4.1 Flash)"),
        ],
    ),
    # ── Tier 1: Major providers ───────────────────────────────────────
    "openai": ProviderInfo(
        name="openai",
        label="OpenAI",
        base_url=None,
        models=[
            ModelInfo("gpt-5.6-sol", "chat", "GPT-5.6 Sol"),
            ModelInfo("gpt-5.6-terra", "chat", "GPT-5.6 Terra"),
            ModelInfo("gpt-5.6-luna", "chat", "GPT-5.6 Luna"),
            ModelInfo("gpt-image-2", "image", "GPT Image 2"),
        ],
    ),
    "anthropic": ProviderInfo(
        name="anthropic",
        label="Anthropic",
        base_url=None,  # uses custom adapter
        models=[
            ModelInfo("claude-fable-5", "chat", "Claude Fable 5"),
            ModelInfo("claude-opus-5", "chat", "Claude Opus 5"),
            ModelInfo("claude-opus-4-8", "chat", "Claude Opus 4.8"),
            ModelInfo("claude-sonnet-5", "chat", "Claude Sonnet 5"),
            ModelInfo("claude-haiku-4-5", "chat", "Claude Haiku 4.5"),
        ],
    ),
    "google": ProviderInfo(
        name="google",
        label="Google AI",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        models=[
            ModelInfo("gemini-3.7-flash", "chat", "Gemini 3.7 Flash"),
            ModelInfo("gemini-3.6-flash", "chat", "Gemini 3.6 Flash"),
            ModelInfo("gemini-3.5-flash", "chat", "Gemini 3.5 Flash"),
            ModelInfo("gemini-3.1-pro-preview", "chat", "Gemini 3.1 Pro (Preview)"),
            ModelInfo("gemini-2.5-pro", "chat", "Gemini 2.5 Pro"),
            ModelInfo("gemini-3.1-flash-image", "image", "Gemini Image (Nano Banana 2)"),
        ],
    ),
    "xai": ProviderInfo(
        name="xai",
        label="xAI",
        base_url="https://api.x.ai/v1",
        models=[
            ModelInfo("grok-4.3", "chat", "Grok 4.3"),
            ModelInfo("grok-3", "chat", "Grok 3"),
            ModelInfo("grok-imagine-image", "image", "Grok Image"),
        ],
    ),
    "deepseek": ProviderInfo(
        name="deepseek",
        label="DeepSeek",
        base_url="https://api.deepseek.com",
        models=[
            ModelInfo("deepseek-v4-pro", "chat", "DeepSeek V4 Pro"),
            ModelInfo("deepseek-v4-flash", "chat", "DeepSeek V4 Flash"),
        ],
    ),
    "mistral": ProviderInfo(
        name="mistral",
        label="Mistral AI",
        base_url="https://api.mistral.ai/v1",
        models=[
            ModelInfo("mistral-medium-latest", "chat", "Mistral Medium 3.5"),
            ModelInfo("mistral-small-latest", "chat", "Mistral Small 4"),
            ModelInfo("mistral-large-latest", "chat", "Mistral Large 3"),
            ModelInfo("codestral-latest", "chat", "Codestral"),
        ],
    ),
    # ── Tier 2: Research & agentic platforms ──────────────────────────
    "perplexity": ProviderInfo(
        name="perplexity",
        label="Perplexity",
        base_url=None,  # uses custom adapter
        models=[
            ModelInfo("sonar-pro", "chat", "Sonar Pro"),
            ModelInfo("sonar", "chat", "Sonar"),
        ],
    ),
    "manus": ProviderInfo(
        name="manus",
        label="Manus",
        base_url=None,  # uses custom adapter
        models=[
            ModelInfo("manus-agent", "chat", "Manus Agent"),
        ],
    ),
    # ── Tier 3: Inference platforms ───────────────────────────────────
    "groq": ProviderInfo(
        name="groq",
        label="Groq",
        base_url="https://api.groq.com/openai/v1",
        models=[
            ModelInfo("openai/gpt-oss-120b", "chat", "GPT-OSS 120B"),
            ModelInfo("llama-3.3-70b-versatile", "chat", "Llama 3.3 70B"),
            ModelInfo("meta-llama/llama-4-scout-17b-16e-instruct", "chat", "Llama 4 Scout"),
            ModelInfo("qwen/qwen3-32b", "chat", "Qwen3 32B"),
        ],
    ),
    "together": ProviderInfo(
        name="together",
        label="Together AI",
        base_url="https://api.together.ai/v1",
        models=[
            ModelInfo("meta-llama/Llama-3.3-70B-Instruct-Turbo", "chat", "Llama 3.3 70B"),
            ModelInfo("Qwen/Qwen2.5-72B-Instruct-Turbo", "chat", "Qwen 2.5 72B"),
            ModelInfo("deepseek-ai/DeepSeek-R1", "chat", "DeepSeek R1"),
        ],
    ),
    "fireworks": ProviderInfo(
        name="fireworks",
        label="Fireworks AI",
        base_url="https://api.fireworks.ai/inference/v1",
        models=[
            ModelInfo("accounts/fireworks/models/llama-v3p3-70b-instruct", "chat", "Llama 3.3 70B"),
            ModelInfo("accounts/fireworks/models/deepseek-v3", "chat", "DeepSeek V3"),
            ModelInfo("accounts/fireworks/models/qwen2p5-72b-instruct", "chat", "Qwen 2.5 72B"),
        ],
    ),
    "openrouter": ProviderInfo(
        name="openrouter",
        label="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        models=[
            ModelInfo("openai/gpt-5.5-pro", "chat", "GPT-5.5 Pro"),
            ModelInfo("anthropic/claude-opus-5", "chat", "Claude Opus 5"),
            ModelInfo("google/gemini-3.5-flash", "chat", "Gemini 3.5 Flash"),
            ModelInfo("x-ai/grok-4.3", "chat", "Grok 4.3"),
        ],
    ),
    "orcarouter": ProviderInfo(
        name="orcarouter",
        label="OrcaRouter",
        base_url="https://api.orcarouter.ai/v1",
        models=[
            ModelInfo("orcarouter/auto", "chat", "Auto (smart routing)"),
            ModelInfo("openai/gpt-5.5", "chat", "GPT-5.5"),
            ModelInfo("google/gemini-3.5-flash", "chat", "Gemini 3.5 Flash"),
            ModelInfo("anthropic/claude-opus-5", "chat", "Claude Opus 5"),
            ModelInfo("grok/grok-4.3", "chat", "Grok 4.3"),
            ModelInfo("deepseek/deepseek-v4-pro", "chat", "DeepSeek V4 Pro"),
            ModelInfo("minimax/minimax-m2.7", "chat", "MiniMax M2.7"),
            ModelInfo("qwen/qwen3.7-max", "chat", "Qwen3.7 Max"),
        ],
    ),
    "sambanova": ProviderInfo(
        name="sambanova",
        label="SambaNova",
        base_url="https://api.sambanova.ai/v1",
        models=[
            ModelInfo("Meta-Llama-3.3-70B-Instruct", "chat", "Llama 3.3 70B"),
            ModelInfo("DeepSeek-R1", "chat", "DeepSeek R1"),
        ],
    ),
    "cerebras": ProviderInfo(
        name="cerebras",
        label="Cerebras",
        base_url="https://api.cerebras.ai/v1",
        models=[
            ModelInfo("llama-3.3-70b", "chat", "Llama 3.3 70B"),
        ],
    ),
    # ── Tier 4: Media generation ──────────────────────────────────────
    "stability": ProviderInfo(
        name="stability",
        label="Stability AI",
        base_url=None,  # custom adapter
        models=[
            ModelInfo("sd3.5-large", "image", "Stable Diffusion 3.5 Large"),
            ModelInfo("sd3.5-medium", "image", "Stable Diffusion 3.5 Medium"),
            ModelInfo("stable-image-ultra", "image", "Stable Image Ultra"),
            ModelInfo("stable-image-core", "image", "Stable Image Core"),
        ],
    ),
    "replicate": ProviderInfo(
        name="replicate",
        label="Replicate",
        base_url=None,  # custom adapter
        models=[
            ModelInfo("black-forest-labs/flux-1.1-pro", "image", "Flux 1.1 Pro"),
            ModelInfo("black-forest-labs/flux-schnell", "image", "Flux Schnell"),
            ModelInfo("stability-ai/sdxl", "image", "SDXL"),
        ],
    ),
    "fal": ProviderInfo(
        name="fal",
        label="fal.ai",
        base_url=None,  # custom adapter
        models=[
            ModelInfo("fal-ai/flux-pro/v1.1", "image", "Flux Pro 1.1"),
            ModelInfo("fal-ai/flux/schnell", "image", "Flux Schnell"),
            ModelInfo("fal-ai/stable-diffusion-v3-medium", "image", "SD3 Medium"),
        ],
    ),
    "elevenlabs": ProviderInfo(
        name="elevenlabs",
        label="ElevenLabs",
        base_url=None,  # custom adapter
        models=[
            ModelInfo("eleven_multilingual_v2", "audio", "Multilingual V2"),
            ModelInfo("eleven_turbo_v2_5", "audio", "Turbo V2.5"),
        ],
    ),
    # ── Chinese AI providers ────────────────────────────────────────
    "sensenova": ProviderInfo(
        name="sensenova",
        label="SenseNova",
        base_url="https://token.sensenova.cn/v1",
        models=[
            ModelInfo("sensenova-u1-fast", "image", "SenseNova U1 Fast"),
            ModelInfo("sensenova-6.7-flash-lite", "chat", "SenseNova 6.7 Flash Lite"),
            ModelInfo("deepseek-v4-flash", "chat", "DeepSeek V4 Flash (SenseNova)"),
        ],
    ),
    # ── Custom endpoint ───────────────────────────────────────────────
    "custom": ProviderInfo(
        name="custom",
        label="Custom Endpoint",
        base_url=None,
        models=[],
    ),
}


def _load_providers_from_files() -> dict[str, ProviderInfo]:
    """Load the provider catalog from /cloud_providers/*.json.

    One JSON file per provider ({name, label, base_url, order, models, and
    optional description / description_zh / key_url for the picker}) so
    contributors add or update providers without touching Python. Mirrors the
    agent registry's layout: an env override, then a walk up from this file for
    a ``cloud_providers/`` dir (matches both the in-image copy and the repo
    root). Returns {} when no files exist, in which case the built-in dict
    above is used unchanged.
    """
    import json
    import os
    from pathlib import Path

    d = None
    env = os.environ.get("CLOUD_PROVIDERS_DIR")
    if env and Path(env).is_dir():
        d = Path(env)
    else:
        here = Path(__file__).resolve()
        for parent in here.parents:
            c = parent / "cloud_providers"
            if c.is_dir() and any(c.glob("*.json")):
                d = c
                break
    if d is None:
        return {}

    entries: list[tuple[float, ProviderInfo]] = []
    for f in sorted(d.glob("*.json")):
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        name = data.get("name") or f.stem
        entries.append((
            data.get("order", 999),
            ProviderInfo(
                name=name,
                label=data.get("label") or name,
                base_url=data.get("base_url"),
                models=[
                    ModelInfo(m["id"], m.get("category", "chat"), m.get("label", m["id"]))
                    for m in data.get("models", []) if isinstance(m, dict) and m.get("id")
                ],
                description=data.get("description"),
                description_zh=data.get("description_zh"),
                key_url=data.get("key_url"),
            ),
        ))
    entries.sort(key=lambda x: x[0])
    return {p.name: p for _, p in entries}


PROVIDERS: dict[str, ProviderInfo] = _load_providers_from_files() or _BUILTIN_PROVIDERS


def get_provider(name: str) -> Optional[ProviderInfo]:
    return PROVIDERS.get(name)


def validate_provider_model(provider: str, model: str) -> Optional[ModelInfo]:
    if provider in ("custom", ANTHROPIC_COMPAT):
        return ModelInfo(model, "chat", model)
    prov = PROVIDERS.get(provider)
    if not prov:
        return None
    for m in prov.models:
        if m.id == model:
            return m
    # Known providers accept any model — the registry list is curated suggestions,
    # not a hard restriction. Users may use newer or older model IDs.
    return ModelInfo(model, "chat", model)


def providers_catalog() -> list[dict]:
    """Return the full provider catalog for the frontend."""
    return [
        {
            "name": p.name,
            "label": p.label,
            "base_url": p.base_url,
            "description": p.description,
            "description_zh": p.description_zh,
            "key_url": p.key_url,
            "models": [
                {"id": m.id, "category": m.category, "label": m.label}
                for m in p.models
            ],
        }
        for p in PROVIDERS.values()
    ]


async def list_models_live(provider: str, api_key: str, base_url: Optional[str] = None) -> list[dict]:
    """Ask the provider's API which models this key can actually use.

    Anthropic has a native /v1/models; everything else speaks the
    OpenAI-compatible ``GET {base}/models``. Raises on HTTP errors so a 401
    (bad key) surfaces to the caller, which may fall back to the static
    catalog for non-auth failures.
    """
    import httpx

    if provider == "tokenpay":
        from app.services.tokenpay import list_models
        return await list_models(api_key)

    if provider in ("anthropic", ANTHROPIC_COMPAT):
        models_url = anthropic_endpoint(base_url).replace("/messages", "/models?limit=100")
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.get(models_url, headers=anthropic_headers(api_key, base_url))
            r.raise_for_status()
            data = r.json().get("data", [])
            return [
                {"id": m["id"], "label": m.get("display_name") or m["id"], "category": "chat"}
                for m in data if m.get("id")
            ]

    prov = PROVIDERS.get(provider)
    base = (base_url or (prov.base_url if prov else None) or "https://api.openai.com/v1").rstrip("/")
    async with httpx.AsyncClient(timeout=20) as http:
        r = await http.get(f"{base}/models", headers={"Authorization": f"Bearer {api_key}"})
        r.raise_for_status()
        data = r.json().get("data", [])
        out = []
        for m in data:
            mid = m.get("id") if isinstance(m, dict) else None
            if mid:
                out.append({"id": mid, "label": mid, "category": "chat"})
        out.sort(key=lambda x: x["id"])
        return out[:300]


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------

async def _refresh_google_token(refresh_token: str) -> str:
    """Refresh a Google OAuth access token using the refresh token."""
    import httpx
    from app.config import config
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post("https://oauth2.googleapis.com/token", data={
            "client_id": config.GOOGLE_OAUTH_CLIENT_ID,
            "client_secret": config.GOOGLE_OAUTH_CLIENT_SECRET,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        })
        r.raise_for_status()
        return r.json()["access_token"]


def _openai_address(provider: str, base_url: Optional[str]) -> Optional[str]:
    """Where a provider with an API like OpenAI's is reached; None for OpenAI itself."""
    if base_url:
        address = base_url.rstrip("/")
        return address if address.endswith("/v1") else address + "/v1"
    prov = PROVIDERS.get(provider)
    return prov.base_url if prov else None


async def chat_completion(
    api_key: str,
    provider: str,
    model: str,
    messages: list[dict],
    system_prompt: Optional[str] = None,
    max_tokens: Optional[int] = None,
    base_url: Optional[str] = None,
    bot: Optional[str] = None,
    rule: RetryRule = RATE_LIMITED_RULE,
) -> str:
    """Call a chat completion API and return the text response. ``bot`` is the
    agent the call is for, named in the log."""
    if provider in ("anthropic", ANTHROPIC_COMPAT):
        address = base_url
    else:
        if base_url and base_url.startswith("oauth_refresh:"):
            api_key = await _refresh_google_token(base_url[len("oauth_refresh:"):])
            base_url = None
        address = _openai_address(provider, base_url)
    endpoint = ModelEndpoint(provider, model, api_key, address)
    return await ai_models.complete_chat(endpoint, messages, system_prompt, max_tokens, bot, rule)


async def chat_completion_tools(
    api_key: str,
    provider: str,
    model: str,
    messages: list[dict],
    tools: Optional[list[dict]] = None,
    system_prompt: Optional[str] = None,
    max_tokens: Optional[int] = None,
    base_url: Optional[str] = None,
    bot: Optional[str] = None,
    rule: RetryRule = RATE_LIMITED_RULE,
) -> dict:
    """OpenAI-compatible chat completion WITH function/tool calling.

    Unlike ``chat_completion`` (which returns just text), this returns the raw
    assistant message as a plain dict — ``{"role": "assistant", "content": str,
    "tool_calls": [...]?}`` — so a caller can run a multi-step tool loop and
    re-append the turn to ``messages``. Used by first-party assistant agents
    (Yumi). Only OpenAI-compatible providers are supported.

    The dict also carries the choice's ``finish_reason`` ("stop", "length",
    "tool_calls", "content_filter", ...): an empty answer is no reply only
    after "stop". The caller drops the key before re-appending the turn.
    """
    endpoint = ModelEndpoint(provider, model, api_key, _openai_address(provider, base_url))
    return await ai_models.complete_chat_with_tools(endpoint, messages, tools, system_prompt, max_tokens, bot, rule)


async def image_generation(
    api_key: str,
    provider: str,
    model: str,
    prompt: str,
    base_url: Optional[str] = None,
    bot: Optional[str] = None,
    rule: RetryRule = RATE_LIMITED_RULE,
) -> tuple[bytes, str]:
    """Call an image generation API. Returns (image_bytes, format)."""
    endpoint = ModelEndpoint(provider, model, api_key, _openai_address(provider, base_url))
    return await ai_models.generate_image(endpoint, prompt, bot, rule)


async def audio_generation(
    api_key: str,
    provider: str,
    model: str,
    text: str,
    bot: Optional[str] = None,
    rule: RetryRule = RATE_LIMITED_RULE,
) -> tuple[bytes, str]:
    """Call a text-to-speech API. Returns (audio_bytes, format)."""
    endpoint = ModelEndpoint(provider, model, api_key, _openai_address(provider, None))
    return await ai_models.generate_audio(endpoint, text, bot, rule)
