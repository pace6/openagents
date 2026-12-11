"""The door to bot sources behind business/bot_routines.py (BotSourceDoor).

A source (Erawan, first) answers two routes under the root it sent when it connected:
  GET  {root}/bots                     {"bots": [{agent_name, display_name, what, runs, online, answers}]}
  POST {root}/bots/{agent_name}/pair   {"code"}: 200 once the bot redeemed it, 202 when it will later
Both take Authorization: Bearer <the source's key>; a refusal is {"error": {"message", "code"}}.

The root is the source's word, so every call goes to a public https address, pinned to the address it
was checked at (app/net_security.py). BOT_SOURCE_DEV_HTTP=on lets a local test source on http and a
private address through; it is never set on a deployed Workspace.
"""

import asyncio
import os
from urllib.parse import quote, urlsplit

import httpx

from app.business.bot_routines import SOURCE_RUNS, SourceBot, SourceDoorError
from app.net_security import UnsafeURLError, _PinnedTransport, validate_public_url

LIST_TIMEOUT = 10.0
# The source redeems the code at this Workspace before it answers, so pairing waits on a round trip.
PAIR_TIMEOUT = 30.0
MAX_BOTS = 200


def _dev() -> bool:
    return os.environ.get("BOT_SOURCE_DEV_HTTP", "").strip().lower() == "on"


async def _client(url: str) -> httpx.AsyncClient:
    parts = urlsplit(url)
    if _dev():
        if parts.scheme not in ("http", "https"):
            raise SourceDoorError(400, "the source's address is not a web address", "invalid_source")
        return httpx.AsyncClient(follow_redirects=False, trust_env=False)
    if parts.scheme != "https":
        raise SourceDoorError(400, "the source's address must be https", "invalid_source")
    try:
        pinned = await validate_public_url(url)
    except UnsafeURLError:
        raise SourceDoorError(400, "the source's address is not a public one", "invalid_source")
    return httpx.AsyncClient(transport=_PinnedTransport(pinned, trust_env=False), follow_redirects=False,
                             trust_env=False)


def _refusal(response: httpx.Response) -> SourceDoorError:
    message, code = f"HTTP {response.status_code}", None
    try:
        body = response.json() or {}
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            message = str(err.get("message") or message)[:300]
            code = str(err.get("code") or "") or None
        elif isinstance(body, dict) and body.get("message"):
            message = str(body["message"])[:300]
    except ValueError:
        pass
    return SourceDoorError(response.status_code, message, code)


def _bot(item) -> SourceBot | None:
    if not isinstance(item, dict):
        return None
    name = str(item.get("agent_name") or "").strip()
    if not name:
        return None
    runs = str(item.get("runs") or "cloud").strip().lower()
    return SourceBot(
        agent_name=name[:64],
        display_name=str(item.get("display_name") or name).strip()[:200],
        what=str(item.get("what") or "").strip()[:500],
        runs=runs if runs in SOURCE_RUNS else "cloud",
        online=bool(item.get("online", True)),
        answers=bool(item.get("answers", False)),
    )


async def _bots(root_url: str, key: str) -> list[SourceBot]:
    url = f"{root_url}/bots"
    try:
        async with await _client(url) as client:
            response = await client.get(url, headers={"Authorization": f"Bearer {key}"}, timeout=LIST_TIMEOUT)
    except httpx.HTTPError as exc:
        raise SourceDoorError(502, f"could not reach the source ({type(exc).__name__})", "source_unreachable")
    if response.status_code != 200:
        raise _refusal(response)
    try:
        body = response.json()
    except ValueError:
        raise SourceDoorError(502, "the source's list is not JSON", "source_unreachable")
    if isinstance(body, dict) and isinstance(body.get("data"), dict):
        body = body["data"]
    items = body.get("bots") if isinstance(body, dict) else None
    if not isinstance(items, list):
        raise SourceDoorError(502, "the source's answer has no bots list", "source_unreachable")
    return [bot for bot in (_bot(item) for item in items[:MAX_BOTS]) if bot is not None]


async def _pair(root_url: str, key: str, agent_name: str, code: str) -> bool:
    url = f"{root_url}/bots/{quote(agent_name, safe='')}/pair"
    try:
        async with await _client(url) as client:
            response = await client.post(url, headers={"Authorization": f"Bearer {key}"}, json={"code": code},
                                         timeout=PAIR_TIMEOUT)
    except httpx.HTTPError as exc:
        raise SourceDoorError(502, f"could not reach the source ({type(exc).__name__})", "source_unreachable")
    if response.status_code == 202:
        return False
    if 200 <= response.status_code < 300:
        return True
    raise _refusal(response)


class HttpBotSourceDoor:
    """Sync, for the request's worker thread (no event loop of its own), as the answer-key probe."""

    def bots(self, root_url, key):
        return asyncio.run(_bots(root_url, key))

    def pair(self, root_url, key, agent_name, code):
        return asyncio.run(_pair(root_url, key, agent_name, code))
