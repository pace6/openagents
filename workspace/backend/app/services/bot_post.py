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

The same tool writes to one person or bot directly (#190): a bot may start a
conversation, as a person may, with anyone it may use. People are named by
their Workspace id or by a name nobody else has, never by email.

A post, new or a reply, may carry files from Files (Pixel Team #66;
Boundary checks which readers can open the file).
"""

from sqlalchemy import select

from app.business.bot_tools import bot_tool_mention_targets
from app.models import Channel, ChannelMember
from app.services import bot_files
from app.services.bot_paging import schemas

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
        "name": "workspace_list_people",
        "description": (
            "Everyone you can write to directly: the team's people with their Workspace ids, and the bots you may "
            "use by @name. The person argument of workspace_post_message and an issue's assignee take these ids."
        ),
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
            "Post a message under your name in a room you are in, or directly to one person or bot (person), at any "
            "time, asked or not. Name a room or a person, not both. Use workspace_post_reply to answer in the original thread. "
            "Limit: 16,000 characters. Split longer posts or attach a file. "
            "When a wake is answered in another room, pass its reference here. "
            "Send the same key again if you retry, so the message is posted once."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot": {"type": "string", "description": "Your @name in the team. Optional when the person has one bot of your kind."},
                "room": {"type": "string", "description": "The room's title (\"Bug Report\" or \"#Bug Report\") or name, from workspace_list_rooms."},
                "person": {"type": "string", "description": "For a direct message: the person's id or the bot's @name, from workspace_list_people. A name works when only one has it."},
                "reference": {"type": "string", "description": "The wake's reference when this post answers it from another room."},
                "text": {"type": "string", "description": (
                    "The message, in Markdown. @name a bot or person to call them; @bots calls every other bot "
                    "in the room and no person, @everyone every person and no bot. May be empty when files "
                    "are given.")},
                "files": bot_files.ATTACH,
                "key": {"type": "string", "description": "Any id you choose for this one message; the same key again is not posted twice."},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
]

TOOLS[:2] = schemas(TOOLS[:2])
NAMES = {t["name"] for t in TOOLS}


def called_room_bots(db, channel, bot: str, text: str) -> list:
    members = db.execute(
        select(ChannelMember.agent_name).where(ChannelMember.channel_id == channel.id)
    ).scalars().all()
    return bot_tool_mention_targets(members, bot, text)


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
