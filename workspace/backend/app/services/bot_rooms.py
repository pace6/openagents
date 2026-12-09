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

import time

from app.services.bot_paging import schemas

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

