"""Translate conversation-read results to the existing event response shape."""

import json
from contextlib import contextmanager
from functools import partial

from app import cache
from app.business.conversations import Message
from app.services.virtual_rooms import public_metadata


_binding = None
_direct_posts = None


def bind_conversation_reads(operations, open_scope):
    global _binding
    _binding = (operations, open_scope)


def bind_direct_messages(rest, hosted):
    global _direct_posts
    _direct_posts = (rest, hosted)


async def post_direct_event(event, context, *, key=None, item=None, hosted=False, schedule=None):
    """Authorize an event and translate it to the direct-message driving ports."""
    from openagents.core.onm_mods import EventRejected
    from app.mods.auth import AuthMod

    if await AuthMod().process(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    message = Message(event.id, event.network, event.type, event.source, event.target,
                      event.timestamp, event.payload, event.metadata, event.visibility)
    key = str(key) if key else None
    _, open_scope = _binding
    rest, cloud = _direct_posts
    with open_scope(context.extra["db"], event.network, schedule=schedule):
        operations = cloud if hosted else rest
        if item:
            return await operations.answer(item, message, key)
        return await operations.send_message(message, key)


@contextmanager
def conversation_reads(session, workspace_id, **scope):
    operations, open_scope = _binding
    with open_scope(session, workspace_id, **scope):
        yield operations


@contextmanager
def conversation_writes(session, workspace_id, **scope):
    operations, open_scope = _binding
    with open_scope(session, workspace_id, **scope):
        yield operations.work, operations.messages


def publish_notices(workspace_id, notices):
    for notice in sorted(notices, key=lambda row: (row.timestamp, row.id)):
        snapshot = event_payload(notice)
        del snapshot["visibility"]  # The notice feed has always omitted this field.
        cache.publish_event(f"ws:{workspace_id}:events", json.dumps(
            snapshot, default=str, separators=(",", ":"),
        ).encode())


def publish_message_feed(workspace_id, snapshot, notices=()):
    cache.publish_event(f"ws:{workspace_id}:events", json.dumps(
        snapshot, default=str, separators=(",", ":"),
    ).encode())
    publish_notices(workspace_id, notices)


def append_for_caller(session, message, notice_output=None):
    with conversation_writes(session, message.network_id) as (work, messages):
        appended = messages.append(message)
        if notice_output is not None:
            notice_output.extend(appended.notices)
        elif appended.notices:
            # This caller uses polling for posts and publishes only notices to the feed.
            work.after_caller_commit(partial(publish_notices, message.network_id, appended.notices))
        return appended.message


def event_payload(event):
    metadata = event.metadata if isinstance(event, Message) else event.metadata_
    return {
        "id": event.id,
        "type": event.type,
        "source": event.source,
        "target": event.target,
        "payload": event.payload,
        "metadata": public_metadata(event.target, metadata),
        "timestamp": event.timestamp,
        "visibility": event.visibility,
    }
