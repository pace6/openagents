"""The call that wakes a Grok Bot: a POST to its routine's webhook."""

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

from app.infrastructure.agent_runtimes.bot_call import (
    CONNECT_LIMIT, AgentRunError, Callee, RetryRule, call_with_retry,
)


async def wake_routine(url: str, key: str, body: dict, callee: Callee, rule: RetryRule, *, any_host: bool) -> None:
    """Returns once the routine took the wake: its run was started, not finished. Unless `any_host`, each try
    first checks that the address is a public one."""

    async def attempt() -> None:
        if not any_host and not await _public_address(urlsplit(url).hostname or ""):
            raise AgentRunError("Could not reach Grok Bot's routine webhook (its address isn't a public one).")
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=CONNECT_LIMIT),
                                     follow_redirects=False) as http:
            response = await http.post(url, headers={"Authorization": f"Bearer {key}"}, json=body)
        response.raise_for_status()

    try:
        await call_with_retry(attempt, callee, rule)
    except httpx.HTTPStatusError as exc:
        raise AgentRunError(_refusal(exc.response)) from exc
    except httpx.HTTPError as exc:
        raise AgentRunError(f"Could not reach Grok Bot's routine webhook ({exc.__class__.__name__}).") from exc


async def _resolve(host: str) -> set:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return {info[4][0] for info in infos}


async def _public_address(host: str) -> bool:
    """True when every address ``host`` resolves to is a public one. A name that does not resolve is a
    connection that was not made."""
    try:
        addrs = await _resolve(host)
    except OSError as exc:
        raise httpx.ConnectError(f"could not resolve {host}") from exc
    return bool(addrs) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs)


def _refusal(r: httpx.Response) -> str:
    try:
        data = r.json()
        said = str(data.get("error") or data.get("message") or "") if isinstance(data, dict) else ""
    except ValueError:
        said = r.text[:200]
    lowered = said.lower()
    if r.status_code in (401, 403):
        return "Grok Bot refused the routine key. Paste the routine's Webhook key again in Connect Agent."
    if r.status_code == 404:
        return "Grok Bot no longer knows this routine webhook. Paste the current one in Connect Agent."
    if "disabled" in lowered:
        return "Grok Bot's routine is switched off. Turn it on in Grok Bot, then ask again."
    if "rate limit" in lowered:
        return "Grok Bot has started too many routine runs for now. Ask again in a little while."
    return f"Grok Bot's routine webhook answered HTTP {r.status_code}" + (f": {said[:200]}" if said else "")
