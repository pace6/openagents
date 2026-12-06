# -*- coding: utf-8 -*-
"""
What a bot knows of the rooms it is in, beyond the one it is answering in
(Pixel Team #34): a personal assistant is asked "what went on today", and
every room used to be a world of its own to it.

Three tools, for the bots that run here (Pixel Bot, Hermes, through
/v1/bot-tools) and those over MCP (Grok Bot, ChatGPT dots):

- workspace_room_activity: the rooms the bot is in, what was said in each
  lately, newest room first
- workspace_read_room: one of those rooms' recent messages, in full
- workspace_search_rooms: where in those rooms something was said

Only rooms the bot has joined, never a direct chat, and of those only the
ones the person (or bot) who asked may see themselves: a public room for
anyone in the team, a private room only for its own members. So a bot never
tells a room what was said in a private room the asker is not in, and a
guest asking learns nothing of other rooms.
"""

from app.business.conversations import AssistantHistory, LatestHistory, RoomHistory
from app.read_composition import conversation_reads
from app.services.bot_paging import Group, InvalidCursor, Page, batches, schemas
from app.services.event_store import ChatKind, Channels, EventMatch, EventStore, Latest, Order, Service, Since
import time

from sqlalchemy import select

TOOLS = [
    {
        "name": "workspace_room_activity",
        "description": (
            "What was said lately in the rooms you are in (that the person asking may see): each room's "
            "name and its latest messages, newest room first. For \"what went on today\", \"which rooms "
            "did you talk in\" or an overview."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The reference you were given, exactly as received."},
                "hours": {"type": "integer", "description": "How far back, in hours (default 24, at most 168)."},
            },
            "required": ["reference"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_read_room",
        "description": "Read a room you are in, oldest first. For a private note, use this room and optional before/after counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The reference you were given, exactly as received."},
                "room": {"type": "string", "description": "The room's name, as workspace_room_activity lists it."},
                "limit": {"type": "integer", "description": "Messages per page (default 40)."},
                "before": {"type": "integer", "minimum": 0, "maximum": 100, "description": "Messages before a private note's source message."},
                "after": {"type": "integer", "minimum": 0, "maximum": 100, "description": "Messages after a private note's source message."},
            },
            "required": ["reference", "room"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_search_rooms",
        "description": "Where in the rooms you are in something was said: the matching messages, newest first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference": {"type": "string", "description": "The reference you were given, exactly as received."},
                "query": {"type": "string", "description": "Words to look for."},
            },
            "required": ["reference", "query"],
            "additionalProperties": False,
        },
    },
]
TOOLS = schemas(TOOLS)
NAMES = {t["name"] for t in TOOLS}

_PER_ROOM = 4
_ROOM_CHAT = EventMatch(chat=ChatKind.INCLUDING_MISSING, exclude_routing=True, unrecalled=True)


def _text(t: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": t}], "isError": error}


def _rooms(db, cfg, asker: str) -> list:
    """The bot's rooms the asker may see: [(Channel, label)]."""
    from app.models import Channel, ChannelMember
    from app.services.message_attachments import _sender
    from app.services.visibility import can_view_channel
    wid = str(cfg.workspace_id)
    # The bot asking for itself, working without a wake, sees every room it is in (Pixel Team #44).
    itself = asker == f"openagents:{cfg.agent_name}"
    who = _sender(db, wid, asker or "")
    if not itself and (who is None or (who.kind == "human" and not who.role)):
        return []
    rows = db.execute(
        select(Channel).join(ChannelMember, ChannelMember.channel_id == Channel.id).where(
            Channel.workspace_id == wid,
            ChannelMember.agent_name == cfg.agent_name,
            Channel.status == "active",
        )
    ).scalars().all()
    out = []
    for ch in rows:
        if ch.name.startswith("dm:") or not (itself or can_view_channel(db, wid, who, ch)):
            continue
        out.append((ch, ch.title or ch.name))
    return out


def message_line(event) -> str:
    from app.services.cloud_agent import speaker_label
    from app.services.virtual_rooms import describe_attachments

    when = time.strftime("%d %b %H:%M", time.gmtime(event.timestamp / 1000 + 7 * 3600))
    payload = event.payload or {}
    source = event.source or ""
    speaker = speaker_label(source, payload)
    if source.startswith("openagents:"):
        speaker = "@" + speaker
    content = payload.get("content") or ""
    return f"  {when} [{speaker}] (id {event.id}) {content}{describe_attachments(payload)}"


def _page_messages(db, wid, rooms, offset, *, words=()):
    from dataclasses import replace
    store = EventStore(db, wid, Service())
    match = replace(_ROOM_CHAT, text_words=words)
    scope = Channels(tuple(rooms))
    return batches(lambda start, size: store.read_messages(scope, Latest(size, offset=start), match), offset)


def activity(db, cfg, asker: str, args: dict) -> dict:
    try:
        hours = max(1, min(168, int(args.get("hours") or 24)))
    except (TypeError, ValueError):
        hours = 24
    rooms = _rooms(db, cfg, asker)
    if not rooms:
        return _text("You are in no room the person asking may see.")
    label = {ch.name: name for ch, name in rooms}
    now = int(time.time() * 1000)
    page = Page.open(args, "activity", cfg.workspace_id, cfg.agent_name, asker, hours, snapshot=now)
    since = page.snapshot - hours * 3600 * 1000
    store = EventStore(db, cfg.workspace_id, Service())
    active = [(target.removeprefix("channel/"), count) for target, count, _ in
              store.summarize_messages_by_room(Channels(tuple(label)), since, _ROOM_CHAT)]
    quiet = [(name, 0) for name in sorted(set(label) - {name for name, _ in active})]

    def items():
        for name, count in (active + quiet)[page.offset:]:
            if not count:
                yield f"Quiet in that time: #{label[name]} (room {name})"
                continue
            rows = store.read_messages(Channels((name,)), Since(since, _PER_ROOM), _ROOM_CHAT)
            suffix = f" (last {_PER_ROOM}; use workspace_read_room for the rest)" if count > _PER_ROOM else ""
            yield Group(f"#{label[name]} ({count} messages) (room {name}){suffix}",
                        tuple(message_line(row) for row in reversed(rows)))

    return _text(page.render(items(), header=f"Room activity in the last {hours} hours, newest room first (ICT).",
                             remaining="rooms"))


def read_room(db, cfg, asker: str, args: dict) -> dict:
    wanted = (args.get("room") if isinstance(args.get("room"), str) else "").strip().lstrip("#").casefold()
    try:
        limit = max(1, int(args.get("limit") or 40))
    except (TypeError, ValueError):
        limit = 40
    rooms = _rooms(db, cfg, asker)
    match = next(((ch, n) for ch, n in rooms if wanted in (n.casefold(), ch.name.casefold())), None)
    if match is None:
        names = ", ".join(f"#{n}" for _, n in rooms[:30]) or "none"
        return _text(f"Not a room you are in that the person asking may see. Your rooms: {names}.", error=True)
    ch, name = match
    page = Page.open(args, "room", cfg.workspace_id, cfg.agent_name, asker, ch.name, limit)
    reads = conversation_reads(db, cfg.workspace_id)
    msgs = batches(lambda offset, size: reads.read_room(
        RoomHistory(ch.name, LatestHistory(size, offset)), may_read=True,
    ).rows, page.offset)
    return _text(page.render((message_line(row) for row in msgs),
                             header=f"#{name} (room {ch.name}), oldest first on this page (ICT).",
                             remaining="older messages", limit=limit, reverse=True,
                             empty=f"#{name}: nothing said yet."))


def search(db, cfg, asker: str, args: dict) -> dict:
    query = (args.get("query") if isinstance(args.get("query"), str) else "").strip()
    if len(query) < 2:
        return _text("Give a word or two to look for.", error=True)
    rooms = _rooms(db, cfg, asker)
    label = {ch.name: name for ch, name in rooms}
    page = Page.open(args, "room-search", cfg.workspace_id, cfg.agent_name, asker, query)
    words = tuple(query.split())
    hits = _page_messages(db, str(cfg.workspace_id), label, page.offset, words=words)
    def lines():
        for row in hits:
            room = row.target.removeprefix("channel/")
            yield f"#{label[room]} (room {room})\n{message_line(row)}"
    return _text(page.render(lines(), header="Matches in your rooms, newest first (ICT).",
                             remaining="older matches", empty=f"Nothing in your rooms says \"{query}\"."))


def read_assistant_room(db, cfg, name: str, args: dict, *, tail="") -> str:
    from fastapi import HTTPException
    from app.services import virtual_rooms
    from app.services.access_model import Principal
    from app.services.event_store import Agent

    viewer = Principal("agent", agent_name=cfg.agent_name)
    before = max(0, min(100, int(args.get("before", virtual_rooms.CONTEXT_BEFORE))))
    after = max(0, min(100, int(args.get("after", virtual_rooms.CONTEXT_AFTER))))
    page = Page.open(args, "virtual-thread" if tail else "virtual-room", cfg.workspace_id, cfg.agent_name, name, before, after)
    history = conversation_reads(db, cfg.workspace_id, viewer=viewer).read_room(
        AssistantHistory(name, before, after), may_read=True,
    )
    if history.private_note is None:
        raise HTTPException(404, "Room no longer exists.")
    rows, note = history.rows, history.private_note
    note_text = "The private note from your owner:\n" + message_line(note)
    lines = [note_text] + [message_line(row) for row in reversed(rows) if row.id != note.id]
    text = page.render(lines[page.offset:], remaining="messages around the note", reverse=True, tail=tail)
    if not page.offset and not EventStore(db, cfg.workspace_id, Agent(viewer)).confirm_virtual_read(
        name, cfg.agent_name, note.id,
    ):
        raise HTTPException(404, "Room no longer exists.")
    return text


def call(db, name: str, cfg, fields: dict, args: dict) -> dict:
    """One of the room tools for the bot `cfg`; the asker is the reference's sender."""
    asker = fields.get("s") if isinstance(fields.get("s"), str) else ""
    if name == "workspace_room_activity":
        try:
            return activity(db, cfg, asker, args)
        except InvalidCursor as exc:
            return _text(str(exc), error=True)
    if name == "workspace_read_room":
        from app.services import virtual_rooms
        requested = args.get("room")
        target = "channel/" + requested.removeprefix("channel/") if isinstance(requested, str) else fields.get("c")
        if virtual_rooms.is_virtual_target(target):
            from fastapi import HTTPException

            try:
                return _text(read_assistant_room(db, cfg, target.removeprefix("channel/"), args))
            except InvalidCursor as exc:
                return _text(str(exc), error=True)
            except (TypeError, ValueError):
                return _text("Before and after must be integers.", error=True)
            except HTTPException as exc:
                return _text(str(exc.detail), error=True)
        try:
            return read_room(db, cfg, asker, args)
        except InvalidCursor as exc:
            return _text(str(exc), error=True)
    try:
        return search(db, cfg, asker, args)
    except InvalidCursor as exc:
        return _text(str(exc), error=True)

