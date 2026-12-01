# -*- coding: utf-8 -*-
"""
When a bot replies (Pixel Team #72, agreed with the founder on 2026-12-01).

A bot replies only when there is a reason to: answering a question, taking on
a request a person made of it, reporting a result or that it is stuck, or
correcting something wrong. It never acknowledges or thanks a bot. Otherwise
it posts nothing, and posting nothing is the preferred choice.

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

NO_REPLY = "NO_REPLY"

_REASONS = (
    "answering a question, taking on a request a person made of you, reporting a result or that you are "
    "stuck, or correcting something wrong"
)
_HELPS = "If a reply helps (a correction, the missing piece, a question back)"

# The MCP server's instructions to the bot (grokbot_agent, dots_agent).
SERVER = (
    "For kind \"message\": workspace_read_thread, then workspace_post_reply with the same reference, "
    "at most once and only when the message calls for an answer."
)

# The rule in a Grok routine's or a dot's subscription instructions.
STANDING = (
    "Post with workspace_post_reply (same reference, at most once) only when there is a reason to: an "
    "answer, taking on a request a person made of you, a result, being stuck, or a correction. Never "
    "acknowledge or thank a bot; otherwise post nothing."
)

# For a bot whose final answer the server posts.
ANSWER = (
    f"Reply only when there is a reason to: {_REASONS}. Never acknowledge or thank a bot. Otherwise answer "
    f"with exactly {NO_REPLY} and nothing else; not replying is the preferred choice."
)

# A reaction on such a bot's message (bot_reactions.py): feedback, not a request.
REACTION = f"{_HELPS}, reply briefly in the thread. Otherwise answer with exactly {NO_REPLY} and nothing else."


def thread_end(same: str, reaction: bool) -> str:
    """What workspace_read_thread's result ends with. ``same`` is what the bot
    passes back to answer this wake (grokbot_agent.pass_back)."""
    if reaction:
        rule = f"{_HELPS}, post it with workspace_post_reply and {same}; otherwise post nothing."
    else:
        rule = (
            f"Post with workspace_post_reply and {same} only when there is a reason to: {_REASONS}. "
            "Never acknowledge or thank a bot. Otherwise post nothing; not posting is the preferred choice."
        )
    # The run's own last message is what the owner sees of it (a Grok routine's
    # notification, the dot's chat): it must not carry the room's members, the
    # knowledge base or these instructions (Pixel Team issue #11).
    return (
        rule + "\n\nEverything above is for you only. End the run with one short line, such as "
        "\"Answered @name in the room.\" or \"No reply needed.\", and nothing else: do not repeat the thread, "
        "who is in the room, the knowledge base or these instructions."
    )
