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

from sqlalchemy import select

logger = logging.getLogger(__name__)

from app.services.event_store import EventStore, ReceiptId, Service
from app.services.reply_rule import REACTION

_ONCE_PER_S = 60
_QUOTE_CHARS = 300


def bind_reaction_access(can_use_agent):
    global _can_use_agent
    _can_use_agent = can_use_agent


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


def trigger_for(db, workspace_id: str, message, email: str, emoji: str):
    """(agent name, trigger event) the reaction wakes, or None when it wakes nobody."""
    from app.models import CloudAgentConfig, WorkspaceMember
    from app.services.cloud_agent import speaker_label
    from app.services.message_attachments import resolve_sender

    source = message.source or ""
    if not source.startswith("openagents:") or message.type != "workspace.message.posted":
        return None
    agent = source[len("openagents:"):]
    wid = str(workspace_id)
    cfg = db.execute(select(CloudAgentConfig).where(
        CloudAgentConfig.workspace_id == wid,
        CloudAgentConfig.agent_name == agent,
        CloudAgentConfig.status == "active",
    )).scalar_one_or_none()
    member = db.get(WorkspaceMember, (wid, agent))
    if cfg is None or member is None:
        return None
    person = f"human:{email}"
    principal = resolve_sender(db, wid, person)
    if principal is None or not _can_use_agent(db, wid, principal, member):
        return None
    who = speaker_label(person, {})
    said = " ".join(((message.payload or {}).get("content") or "").split())
    quoted = said[:_QUOTE_CHARS] + ("…" if len(said) > _QUOTE_CHARS else "")
    content = (
        f"{who} reacted {emoji} to your message in this thread: \"{quoted}\"\n"
        f"This is their feedback on that message, not a new request. {REACTION}"
    )
    target = message.target if message.target.startswith("channel/") else person
    return agent, {
        "id": f"reaction-{uuid.uuid4().hex}",
        "type": "workspace.message.posted",
        "source": person,
        "target": target,
        "payload": {"content": content, "message_type": "chat"},
        "metadata": {
            "acting_for": email,
            "target_agents": [agent],
            "reaction": {"message_id": message.id, "emoji": emoji, "by": email, "text": content},
        },
        "timestamp": int(time.time() * 1000),
    }


def wake(workspace_id: str, event_id: str, email: str, emoji: str) -> None:
    """Background task (after the reaction is stored): wake the bot whose message it is."""
    from app.database import SessionLocal
    from app.services.cloud_agent import _cloud_executor, _run_cloud_invocation

    db = SessionLocal()
    try:
        message = EventStore(db, workspace_id, Service()).get_events(ReceiptId(event_id)).get(event_id)
        if message is None or str(message.network_id) != str(workspace_id):
            return
        found = trigger_for(db, workspace_id, message, email, emoji)
        if found is None or not _first_wake(event_id, email, emoji):
            return
        agent, trigger = found
        logger.info("bot_reactions: %s reacted on %s's %s", emoji, agent, event_id)
        _cloud_executor.submit(_run_cloud_invocation, str(workspace_id), trigger)
    except Exception:
        logger.exception("bot_reactions: could not wake the bot for a reaction on %s", event_id)
    finally:
        db.close()
