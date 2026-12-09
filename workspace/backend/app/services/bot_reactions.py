# -*- coding: utf-8 -*-
"""
A person's reaction on a bot's message wakes that bot (Pixel Team issue #21).

The bot is told who reacted with what, to which of its messages, as feedback,
not a new request: it replies in the thread when a reply helps (a correction,
the missing piece, a question back) and otherwise answers exactly NO_REPLY,
which is never posted (reply_rule.py, cloud_agent._post_response). Only a
bot this server runs (a CloudAgentConfig) is woken, only by somebody who may call it, only
when the reaction is added (not taken away), and the same person's same emoji
on the same message wakes it once a minute at most. Bots cannot react, so a
reaction never starts bots answering each other.

A reaction run that fails or is not answered posts no error in the room.
"""

import logging
import time
import uuid

from app.business.conversations import Message
from app.business.reactions import ReactionKey, ReactionWake

logger = logging.getLogger(__name__)

_ONCE_PER_S = 60


def bind_reaction_reads(facts, messages, agents, access, open_scope):
    global _reads, _open_scope
    _reads, _open_scope = (facts, messages, agents, access), open_scope


def reaction_of(event_data: dict):
    """The reaction a trigger stands for, or None for an ordinary message."""
    meta = event_data.get("metadata") or {}
    reaction = meta.get("reaction")
    return reaction if isinstance(reaction, dict) else None


def _first_wake(event_id: str, email: str, emoji: str) -> bool:
    """False when this person's emoji on this message already woke the bot this minute."""
    try:
        from app import cache
        client = cache._lazy_client()
        if client is None:
            return True
        return bool(client.set(f"reaction-wake:{event_id}:{email}:{emoji}", "1", nx=True, ex=_ONCE_PER_S))
    except Exception:
        return True


def _wire(trigger: Message) -> dict:
    return {
        "id": trigger.id, "type": trigger.type, "source": trigger.source,
        "target": trigger.target, "payload": trigger.payload, "metadata": trigger.metadata,
        "timestamp": trigger.timestamp,
    }


class HostedReactionEffects:
    def claim(self, key):
        return _first_wake(key.message_id, key.email, key.emoji)

    def invoke(self, workspace_id, agent, key, trigger):
        from app.services.cloud_agent import _cloud_executor, _run_cloud_invocation

        logger.info("bot_reactions: %s reacted on %s's %s", key.emoji, agent, key.message_id)
        _cloud_executor.submit(_run_cloud_invocation, str(workspace_id), _wire(trigger))


def _operation():
    from app.services.cloud_agent import speaker_label

    facts, messages, agents, access = _reads
    return ReactionWake(facts, HostedReactionEffects(), lambda source: speaker_label(source, {}),
                        lambda: f"reaction-{uuid.uuid4().hex}", lambda: int(time.time() * 1000),
                        messages, agents, access)


def trigger_for(db, workspace_id: str, message, email: str, emoji: str):
    """Prepare the legacy hosted runtime's trigger without claiming or dispatching it."""
    value = Message(message.id, message.network_id, message.type, message.source, message.target,
                    message.timestamp, message.payload, message.metadata_, message.visibility)
    with _open_scope(db, workspace_id):
        found = _operation().trigger_for(str(workspace_id), value, ReactionKey(message.id, email, emoji))
    if found is None:
        return None
    agent, trigger = found
    return agent, _wire(trigger)


def wake(workspace_id: str, event_id: str, email: str, emoji: str) -> None:
    """Run the port in a fresh session after the HTTP transaction commits."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        with _open_scope(db, workspace_id):
            _operation().wake(workspace_id, ReactionKey(event_id, email, emoji))
    except Exception:
        logger.exception("bot_reactions: could not wake the bot for a reaction on %s", event_id)
    finally:
        db.close()
