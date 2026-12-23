"""The call that wakes a ChatGPT dot: a signed POST of an event to the callback ChatGPT gave (Standard Webhooks)."""

import base64
import hashlib
import hmac
import time
from urllib.parse import urlsplit

import httpx

from app.infrastructure.agent_runtimes.bot_call import (
    CONNECT_LIMIT, AgentRunError, Callee, RetryRule, call_with_retry,
)
from app.net_security import UnsafeURLError, _PinnedTransport, validate_public_url


async def send_event(url: str, secret: str, subscription_id: str, event_id: str, body: bytes,
                     callee: Callee, rule: RetryRule) -> None:
    """Returns once ChatGPT took the event. Every try carries the same event id, so ChatGPT can tell a repeat."""

    async def attempt() -> None:
        response = await post_event(url, secret, subscription_id, event_id, body)
        response.raise_for_status()

    await call_with_retry(attempt, callee, rule)


async def post_event(url: str, secret: str, subscription_id: str, event_id: str, body: bytes) -> httpx.Response:
    """One signed POST to a callback, connected to the address it was checked at."""
    problem = check_callback(url)
    if problem:
        raise AgentRunError(problem)
    try:
        pinned = await validate_public_url(url)
    except UnsafeURLError as exc:
        if exc.code == "DNS_RESOLUTION_FAILED":
            raise httpx.ConnectError(str(exc)) from exc
        raise AgentRunError(f"The dot's callback address is not allowed ({exc}).") from exc
    timestamp = int(time.time())
    async with httpx.AsyncClient(
        transport=_PinnedTransport(pinned, trust_env=False),
        follow_redirects=False, trust_env=False, timeout=httpx.Timeout(10.0, connect=CONNECT_LIMIT),
    ) as http:
        return await http.post(url, content=body, headers={
            "Content-Type": "application/json",
            "webhook-id": event_id,
            "webhook-timestamp": str(timestamp),
            "webhook-signature": sign_event(secret, event_id, timestamp, body),
            "X-MCP-Subscription-Id": subscription_id,
        })


def sign_event(secret: str, event_id: str, timestamp: int, body: bytes) -> str:
    key = decode_secret(secret) or b""
    mac = hmac.new(key, f"{event_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def decode_secret(secret: object) -> bytes | None:
    """The signing key a whsec_ secret carries, if it is 24-64 random bytes."""
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        return None
    try:
        raw = base64.b64decode(secret[6:], validate=True)
    except ValueError:
        return None
    return raw if 24 <= len(raw) <= 64 else None


def check_callback(url: object) -> str | None:
    """None when ``url`` can be a callback, else why not."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        return "delivery.url is required"
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username or parts.password or parts.fragment or not parts.hostname:
        return "delivery.url must be a plain https:// URL"
    if parts.port not in (None, 443):
        return "delivery.url must use port 443"
    return None
