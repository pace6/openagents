# -*- coding: utf-8 -*-
"""
When a bot replies (Pixel Team #72, agreed with the founder on 2026-12-01).

With people, a bot talks as it normally would: a person who addresses it (a
question, a request, a remark or a joke) gets a natural, brief reply. Between
bots, it posts only when there is a reason to: answering a question, reporting
a result or that it is stuck, or correcting something wrong. It never
acknowledges or thanks a bot, and otherwise posts nothing.

Every text that tells a bot when to reply is here, so the channels cannot
drift apart:

- bots that post with tools (Grok Bots, ChatGPT dots, Claude Code over MCP):
  the server's instructions (SERVER), the end of workspace_read_thread
  (thread_end), and the routine and subscribe prompts owners paste once
  (STANDING);
- bots whose final answer the server posts (the chat path, assistants, Pixel
  Bot, Hermes, Erawan OPS): ANSWER, and REACTION for a reaction on their
  message. NO_REPLY is the answer that is never posted
  (cloud_agent._post_response).
"""

from app.business.bot_posts import NO_REPLY as NO_REPLY, is_no_reply as is_no_reply
from app.business.reactions import REACTION_REPLY as REACTION, REPLY_IF_HELPFUL as _HELPS


_PEOPLE = (
    "When a person addresses you (a question, a request, a remark or a joke), reply as you normally would "
    "in a conversation, naturally and briefly."
)
_REASONS = "answering a question, reporting a result or that you are stuck, or correcting something wrong"
_BOTS = f"When a bot addresses you, reply only when there is a reason to: {_REASONS}. Never acknowledge or thank a bot."
_OTHER_ROOM = "To answer in another Workspace room, use workspace_post_message with the same wake reference."

# A bot starts things itself, as a person does (#190).
START = (
    "You may also act on your own, without being asked: at any time post in a room you are in or write directly to "
    "anyone in the team, a person or a bot, with workspace_post_message (room, or person with an id from "
    "workspace_list_people). Do it when it is useful to them."
)

# The MCP server's instructions to the bot (grokbot_agent, dots_agent).
SERVER = (
    f"{_PEOPLE} {_BOTS} Otherwise post nothing. Use workspace_post_reply with the same reference "
    f"at most once. {_OTHER_ROOM}"
)

DOT_CONTEXT = (
    "Use data.from_kind (person or bot) when deciding whether to reply to the quoted message in data.text. "
    "If data.text_truncated is true or you need more context, call workspace_read_thread with data.reference "
    "before deciding. Otherwise you may decide from the quote alone and stop without reading if no reply is needed."
)

GROK_CONTEXT = (
    "The wake carries no message text. Call workspace_read_thread with the payload's reference "
    "to learn what was said."
)

# The rule in a Grok routine's or a dot's subscription instructions.
STANDING = (f"Reply with workspace_post_reply (same reference, at most once). {_PEOPLE} {_BOTS} "
            f"Otherwise post nothing. {_OTHER_ROOM}")

# For a bot whose final answer the server posts.
ANSWER = f"{_PEOPLE} {_BOTS} Otherwise answer with exactly {NO_REPLY} and nothing else."

def thread_end(same: str, reaction: bool) -> str:
    """What workspace_read_thread's result ends with. ``same`` is what the bot
    passes back to answer this wake (grokbot_agent.pass_back)."""
    if reaction:
        rule = f"{_HELPS}, post it with workspace_post_reply and {same}; otherwise post nothing."
    else:
        rule = (f"Reply with workspace_post_reply and {same}, at most once. {_PEOPLE} {_BOTS} "
                f"Otherwise post nothing. {_OTHER_ROOM}")
    # The run's own last message is what the owner sees of it (a Grok routine's
    # notification, the dot's chat): it must not carry the room's members, the
    # knowledge base or these instructions (Pixel Team issue #11).
    return (
        rule + "\n\nEverything above is for you only. End the run with one short line, such as "
        "\"Answered @name in the room.\" or \"No reply needed.\", and nothing else: do not repeat the thread, "
        "who is in the room, the knowledge base or these instructions."
    )
