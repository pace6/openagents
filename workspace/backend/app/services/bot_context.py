# -*- coding: utf-8 -*-
"""
Which bot, room and message a tool call over MCP (Grok Bot, ChatGPT dots) acts
for (Pixel Team #44).

A wake hands the bot a reference that names all three, and is good for two
hours. A bot working on its own (a morning round, a follow-up on what people
answered) has none, so every tool also takes the bot's own name, as
workspace_post_message does, with the room or the message it means. The
connection key says whose bots these are; the bot acts in the rooms it is in.

Who the call is for, without a reference: the writer of the named message, as
when that message had woken the bot; with only a room, the bot itself, which
sees every room it is in (bot_rooms).
"""

from typing import Optional

from sqlalchemy import select

NEEDS_ROOM = {"workspace_read_thread", "workspace_post_reply", "workspace_request_approval"}
NEEDS_MESSAGE = {"workspace_read_file"}

_STALE = ("This reference is not yours or has expired. Call again without it: name yourself (bot) "
          "and the room, or the message you answer.")

_UNBOUND = {
    "reference": {"type": "string", "description": (
        "The wake's reference, exactly as received. Without one, name yourself (bot) and the room or the message.")},
    "bot": {"type": "string", "description": "Your @name in the team, when there is no reference. Optional when the person has one bot of your kind."},
    "room": {"type": "string", "description": "The room's title or name, when there is no reference (workspace_list_rooms)."},
    "message": {"type": "string", "description": "A message's id, when there is no reference: the one you answer or whose files you open (workspace_read_room lists ids)."},
}


def unbound(tools: list) -> list:
    """The tools as the MCP servers list them: a reference, or the bot, room and message instead."""
    out = []
    for tool in tools:
        schema = tool.get("inputSchema") or {}
        props = schema.get("properties") or {}
        if "reference" not in props:
            out.append(tool)
            continue
        out.append({**tool, "inputSchema": {
            **schema,
            "properties": {**_UNBOUND, **{k: v for k, v in props.items() if k != "reference"}},
            "required": [r for r in schema.get("required") or [] if r != "reference"],
        }})
    return out


def _message(db, cfg, wanted: str):
    """The message ``wanted`` in a room the bot is in, else None."""
    from app.models import Channel, ChannelMember, EventRecord
    event = db.get(EventRecord, wanted)
    if (event is None or str(event.network_id) != str(cfg.workspace_id)
            or event.type != "workspace.message.posted" or not (event.target or "").startswith("channel/")):
        return None
    member = db.execute(select(ChannelMember.channel_id).join(Channel, Channel.id == ChannelMember.channel_id).where(
        Channel.workspace_id == cfg.workspace_id, Channel.name == event.target.removeprefix("channel/"),
        Channel.status == "active", ChannelMember.agent_name == cfg.agent_name,
    ).limit(1)).scalar_one_or_none()
    return event if member is not None else None


def resolve(db, link, provider: str, name: str, args: dict, by_reference) -> tuple[Optional[tuple], Optional[str]]:
    """((cfg, fields), None) for the call, or (None, why not)."""
    from app.services import bot_post
    from app.services.grokbot_agent import touch_contact

    reference = args.get("reference")
    if isinstance(reference, str) and reference.strip():
        found = by_reference(db, link, reference)
        return (found, None) if found else (None, _STALE)

    cfg, problem = bot_post._bot(db, link, provider, args.get("bot"))
    if cfg is None:
        return None, problem
    # "free": no reference, so what the bot is told to pass back is its name and the room or message.
    fields = {"a": cfg.id, "c": "", "s": f"openagents:{cfg.agent_name}", "d": 0, "free": True}
    wanted = args.get("message").strip() if isinstance(args.get("message"), str) else ""
    if wanted:
        event = _message(db, cfg, wanted)
        if event is None:
            return None, "No message with that id in a room you are in."
        fields.update(c=event.target, s=event.source or fields["s"], e=event.id, ts=event.timestamp)
    elif isinstance(args.get("room"), str) and args["room"].strip():
        channel, problem = bot_post._room(bot_post._rooms(db, cfg), args["room"])
        if channel is None:
            return None, problem
        fields["c"] = f"channel/{channel.name}"
    if name in NEEDS_MESSAGE and not fields.get("e"):
        return None, "Name the message (its id) whose file you open, or pass the wake's reference."
    if name in NEEDS_ROOM and not fields["c"]:
        return None, "Name the room, or the message you answer, or pass the wake's reference."
    touch_contact(db, cfg)
    return (cfg, fields), None
