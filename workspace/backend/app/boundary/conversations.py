"""Translate conversation-read results to the existing event response shape."""

from contextlib import contextmanager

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
