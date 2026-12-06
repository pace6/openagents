"""Translate conversation-read results to the existing event response shape."""

from app.business.conversations import Message
from app.services.virtual_rooms import public_metadata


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
