"""Redis card storage and HTTP model calls for Glance."""

import asyncio
import json

import httpx

from app import cache
from app.business.glance import _json
from app.config import config


def bot_capability(target, capabilities):
    said = (asyncio.run(capabilities(target)) or {}).get("answer")
    return said if isinstance(said, dict) else None


def bot_answer(target, instructions, text):
    response = httpx.post(
        f"{target.root}/answer", headers={"Authorization": f"Bearer {target.api_key}", **target.headers},
        json={"instructions": instructions, "input": text}, timeout=75,
    )
    response.raise_for_status()
    return _json(str((response.json() or {}).get("output") or "")), {}


class HttpGlanceModel:
    def answer(self, instructions, text):
        body = {
            "model": config.GLANCE_LLM_MODEL,
            "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": text}],
            "response_format": {"type": "json_object"},
            "max_tokens": 4000,
        }
        if "openrouter.ai" in config.GLANCE_LLM_BASE_URL:
            # Only providers that do not keep or train on what they are sent.
            body["provider"] = {"data_collection": "deny"}
            body["usage"] = {"include": True}
        response = httpx.post(
            config.GLANCE_LLM_BASE_URL.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {config.GLANCE_LLM_API_KEY}"}, json=body, timeout=60,
        )
        response.raise_for_status()
        data = response.json()
        return json.loads(data["choices"][0]["message"]["content"]), data.get("usage") or {}


class RedisGlanceCards:
    def _read(self, key):
        raw = cache.get_bytes(key)
        if raw is None:
            return None
        try:
            card = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return card if isinstance(card, dict) else None

    def kept(self, key):
        return self._read(key)

    def save_kept(self, key, card, expiry):
        cache.set_bytes(key, json.dumps(card).encode(), expiry)

    def failed(self, key):
        return self._read(key)

    def save_failed(self, key, at, expiry):
        cache.set_bytes(key, json.dumps({"at": at}).encode(), expiry)

    def claim(self, key, seconds):
        client = cache._lazy_client()
        if client is None:
            return False
        try:
            return bool(client.set(key, b"1", nx=True, ex=seconds))
        except Exception:
            return False
