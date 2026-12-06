"""Translate conversation-read results to the existing event response shape."""

import json
from contextlib import contextmanager
from functools import partial

from app import cache
from app.business.conversations import Message
from app.services.virtual_rooms import public_metadata


_binding = None


def bind_conversation_reads(operations, open_scope):
    global _binding
    _binding = (operations, open_scope)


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
            # Callers with a feed of their own publish this batch with their snapshot.
            work.after_caller_commit(partial(
                publish_message_feed, message.network_id, event_payload(appended.message), appended.notices,
            ))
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
