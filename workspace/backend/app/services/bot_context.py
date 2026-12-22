# -*- coding: utf-8 -*-
"""
Which bot, room and message a tool call over MCP (Grok Bot, ChatGPT dots) acts
for (Pixel Team #44).

A wake hands the bot a reference that names all three, and is good for two
hours. A bot working on its own (a morning round, a follow-up on what people
answered) has none, so every tool also takes the bot's own name, as
workspace_post_message does, with the room or the message it means. The
connection key says whose bots these are; the bot acts in the rooms it is in
and in its own direct messages (#190). workspace_read_thread alone also takes
a person: naming somebody who asked for nothing must not make a tool act for them.

Who the call is for, without a reference: the writer of the named message, as
when that message had woken the bot; with only a room, the bot itself, which
sees every room it is in (bot_rooms).
"""

_UNBOUND = {
    "reference": {"type": "string", "description": (
        "The wake's reference, exactly as received. Without one, name yourself (bot) and the room or the message.")},
    "bot": {"type": "string", "description": "Your @name in the team, when there is no reference. Optional when the person has one bot of your kind."},
    "room": {"type": "string", "description": "The room's title or name, when there is no reference (workspace_list_rooms)."},
    "message": {"type": "string", "description": "A message's id, when there is no reference: the one you answer or whose files you open (workspace_read_room lists ids; a direct message to you works too)."},
}
_PERSON = {"type": "string", "description": "To read your direct chat with a person or a bot: their id or name, from workspace_list_people."}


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
            "properties": {**_UNBOUND, **({"person": _PERSON} if tool["name"] == "workspace_read_thread" else {}),
                           **{k: v for k, v in props.items() if k != "reference"}},
            "required": [r for r in schema.get("required") or [] if r != "reference"],
        }})
    return out
