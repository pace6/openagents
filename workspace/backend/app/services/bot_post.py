# -*- coding: utf-8 -*-
"""
A new message from a bot that reaches us over MCP (Grok Bot, ChatGPT dots),
in a room it is in, without waiting to be called. Pace6 issue #7: golf, asked
in ChatGPT to post a report in #Bug Report, could not, because
workspace_post_reply answers one wake, once, in the thread that woke it.

The connection key says whose bots these are; the bot is named (or is the
person's only one of its kind), and the room must have it as a participant,
exactly as a person must be in a room to write there. A key the bot sends with
the post makes a retry land once: a second post with the same key in the same
room within a day is reported as already posted, not posted again.

A new post wakes only the bots it @-names; the router does not pick one, so
a bot's report does not set the room's other bots talking. @bots (or @บอท)
names every other bot in the room and no person (Pixel Team #53).

A post, new or a reply, may carry files from Files (Pixel Team #66;
Boundary checks which readers can open the file).
"""

import re
import time
from typing import Optional

from sqlalchemy import select

from app.models import Channel, ChannelMember
from app.services import bot_files
from app.services.bot_paging import InvalidCursor, Page, schemas
from app.services.event_store import EventMatch, EventStore, ExactTarget, Order, POSTED, Projection, Service, Since

TOOLS = [
    {
        "name": "workspace_list_rooms",
        "description": "The rooms of the team you are in, by title and name: the rooms workspace_post_message can post in.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot": {"type": "string", "description": "Your @name in the team. Optional when the person has one bot of your kind."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_post_message",
        "description": (
            "Post a message under your name in a room you are in. Use workspace_post_reply to answer in the original thread. "
            "Limit: 16,000 characters. Split longer posts or attach a file. "
            "When a wake is answered in another room, pass its reference here. "
            "Send the same key again if you retry, so the message is posted once."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot": {"type": "string", "description": "Your @name in the team. Optional when the person has one bot of your kind."},
                "room": {"type": "string", "description": "The room's title (\"Bug Report\" or \"#Bug Report\") or name, from workspace_list_rooms."},
                "reference": {"type": "string", "description": "The wake's reference when this post answers it from another room."},
                "text": {"type": "string", "description": (
                    "The message, in Markdown. @name a bot or person to call them; @bots calls every other bot "
                    "in the room and no person, @everyone every person and no bot. May be empty when files "
                    "are given.")},
                "files": bot_files.ATTACH,
                "key": {"type": "string", "description": "Any id you choose for this one message; the same key again is not posted twice."},
            },
            "required": ["room"],
            "additionalProperties": False,
        },
    },
]

TOOLS[0] = schemas(TOOLS[:1])[0]
NAMES = {t["name"] for t in TOOLS}

_KEY_WINDOW_MS = 24 * 3600 * 1000
_KEY_MAX = 200


def _text(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _bot(db, link, provider: str, name) -> tuple[Optional[object], Optional[str]]:
    from app.services import grokbot_agent as grok

    bots = grok.agents_of(db, link, provider)
    if not bots:
        return None, "You have no bot of this kind in the team."
    wanted = (name or "").strip().lstrip("@").lower() if isinstance(name, str) else ""
    if wanted:
        for cfg in bots:
            if cfg.agent_name.lower() == wanted:
                return cfg, None
        return None, f"No bot of yours is called @{wanted}. Yours: " + ", ".join("@" + b.agent_name for b in bots) + "."
    if len(bots) == 1:
        return bots[0], None
    return None, "Name the bot: " + ", ".join("@" + b.agent_name for b in bots) + "."


def _rooms(db, cfg) -> list:
    return list(db.execute(
        select(Channel)
        .join(ChannelMember, ChannelMember.channel_id == Channel.id)
        .where(
            Channel.workspace_id == cfg.workspace_id,
            ChannelMember.agent_name == cfg.agent_name,
            Channel.status == "active",
        )
        .order_by(Channel.created_at, Channel.id)
    ).scalars().all())


def _label(channel) -> str:
    return f"#{channel.title} ({channel.name})" if channel.title else f"#{channel.name}"


def _room(rooms: list, wanted) -> tuple[Optional[object], Optional[str]]:
    wanted = (wanted or "").strip() if isinstance(wanted, str) else ""
    wanted = wanted.removeprefix("channel/").lstrip("#").strip()
    if not wanted:
        return None, "Name the room."
    by_name = [c for c in rooms if c.name == wanted]
    if by_name:
        return by_name[0], None
    by_title = [c for c in rooms if (c.title or "").strip().lower() == wanted.lower()]
    if len(by_title) == 1:
        return by_title[0], None
    if len(by_title) > 1:
        return None, "More than one room has that title; name one: " + ", ".join(c.name for c in by_title) + "."
    known = ", ".join(_label(c) for c in rooms) or "none"
    return None, f"You are not in a room called {wanted}. Your rooms: {known}."


def _posted_before(db, cfg, target: str, key: str) -> bool:
    since = int(time.time() * 1000) - _KEY_WINDOW_MS
    rows = EventStore(db, cfg.workspace_id, Service()).read_events(
        ExactTarget(target), Since(since, 500, Order.NEWEST_BY_TIME),
        EventMatch(type=POSTED, source=f"openagents:{cfg.agent_name}"), Projection.METADATA,
    )
    return any((m or {}).get("post_key") == key for m in rows)


def _prose(text: str) -> str:
    # Mentions count outside code and quotes only (as in routers/issues.py).
    return re.sub(r"```[\s\S]*?```|`[^`\n]*`|(?m:^>.*$)", "", text)


def calls_all_bots(text: str) -> bool:
    """@bots or @บอท in a bot's message: every other bot in the room (Pixel Team #53)."""
    from app.business.room_routing import has_bots_only_mention
    return has_bots_only_mention(_prose(text))


def called_room_bots(db, channel, bot: str, text: str) -> list:
    prose = _prose(text)
    members = [n for n in db.execute(
        select(ChannelMember.agent_name).where(ChannelMember.channel_id == channel.id)
    ).scalars().all() if n != bot and n != "__no_response__"]
    if calls_all_bots(text):
        return members
    # Exact handles only. Case-insensitive: a bot writes "@kokkok" for the handle KokKok.
    return [n for n in members
            if re.search(r"(?<![\w@])@" + re.escape(n) + r"(?![\w@-]|\.[\w-])", prose, re.IGNORECASE)]


def files_only_text(attached: list) -> str:
    """A message of files alone carries their names as its text, as the web's and the app's do."""
    return ", ".join(a["filename"] for a in attached)


def with_files(attached: list) -> str:
    return f" with {len(attached)} file{'s' if len(attached) != 1 else ''}" if attached else ""


def called_bots_in(db, workspace_id: str, target: str, bot: str, text: str) -> list:
    """The bots of the room ``target`` that ``text`` @-mentions; none outside a room."""
    if not target.startswith("channel/"):
        return []
    channel = db.execute(
        select(Channel).where(
            Channel.workspace_id == workspace_id,
            Channel.name == target.removeprefix("channel/"),
            Channel.status == "active",
        )
    ).scalar_one_or_none()
    return called_room_bots(db, channel, bot, text) if channel else []


async def call(db, name: str, link, provider: str, args: dict, by_reference, *, read_attachments) -> dict:
    from app.services import grokbot_agent as grok
    from app.services.cloud_agent import _post_response

    reference = args.get("reference") if name == "workspace_post_message" else None
    fields = None
    if reference:
        found = by_reference(db, link, reference)
        if not found:
            return _text("This wake reference is invalid or expired.", error=True)
        cfg, fields = found
        bot = args.get("bot")
        if bot and (not isinstance(bot, str) or bot.strip().lstrip("@").lower() != cfg.agent_name.lower()):
            return _text("This wake reference belongs to a different bot.", error=True)
    else:
        cfg, problem = _bot(db, link, provider, args.get("bot"))
        if cfg is None:
            return _text(problem, error=True)
    rooms = _rooms(db, cfg)
    if name == "workspace_list_rooms":
        try:
            page = Page.open(args, "room-list", cfg.workspace_id, cfg.agent_name)
        except InvalidCursor as exc:
            return _text(str(exc), error=True)
        return _text(page.render(("- " + _label(c) for c in rooms[page.offset:]), header="Your rooms:",
                                 remaining="rooms", empty="You are in no room yet. Someone in the team adds you to one."))

    channel, problem = _room(rooms, args.get("room"))
    if channel is None:
        return _text(problem, error=True)
    text = args.get("text")
    text = text.strip() if isinstance(text, str) else ""
    files = args.get("files")
    if not text and not files:
        return _text("Nothing to post: text is empty.", error=True)
    if len(text) > grok._REPLY_CHARS:
        text = text[:grok._REPLY_CHARS] + "\n\n(cut at 16,000 characters)"
    key = args.get("key")
    key = key.strip()[:_KEY_MAX] if isinstance(key, str) else ""
    target = f"channel/{channel.name}"
    if key and _posted_before(db, cfg, target, key):
        return _text(f"Already posted in {_label(channel)} with this key; not posted again.")
    from app.services import files_write
    try:
        attached = read_attachments(db, cfg, link.owner, channel, None, files)
    except files_write.Refused as r:
        return _text(f"Refused: {r.message}", error=True)

    await _post_response(
        db, cfg.workspace_id, target, cfg.agent_name, text or files_only_text(attached), 0,
        attachments=attached or None,
        explicit_targets=called_room_bots(db, channel, cfg.agent_name, text),
        dispatch_room_mentions=True,
        in_reply_to=fields.get("e") if fields else None,
        extra_metadata={"post_key": key} if key else None,
    )
    grok.touch_contact(db, cfg)
    return _text(f"Posted in {_label(channel)}{with_files(attached)}.")
