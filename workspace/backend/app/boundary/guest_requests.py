"""Bind guest request decisions to their request session and Room staging."""

import asyncio
from contextlib import contextmanager
from dataclasses import replace

from app.business.conversations import AppendedMessage
from app.services import message_staging
from openagents.core.onm_events import Event


def bind_guest_requests(operations, open_scope):
    global _binding
    _binding = operations, open_scope


@contextmanager
def guest_request_operations(db, workspace):
    operations, open_scope = _binding
    with open_scope(db, str(workspace.id)):
        yield operations


def request_room_staging(db, workspace):
    def stage(message, notice):
        event = Event(
            id=message.id, type=message.type, source=message.source, target=message.target,
            payload=message.payload, metadata=message.metadata, timestamp=message.timestamp,
            network=message.network_id, visibility=message.visibility,
        )
        if notice is not None:
            asyncio.run(message_staging.stage_message(event, workspace, db, pinned=notice))
            return None
        notices = []
        posted = message_staging.try_stage_message_blocking(
            event, workspace, db, token=workspace.password_hash, notices=notices,
        )
        if posted is None:
            return None
        return AppendedMessage(replace(message, payload=posted.payload, metadata=posted.metadata,
                                       timestamp=posted.timestamp), tuple(notices))

    return stage


def serialize_request(view) -> dict:
    request = view.request
    return {
        "id": request.id,
        "status": request.status,
        "guest": {"id": request.guest_id, "name": view.guest_name},
        "messageId": request.message_id,
        "content": view.content,
        "createdAt": request.created_at.isoformat() if request.created_at else None,
        "decidedAt": request.decided_at.isoformat() if request.decided_at else None,
    }
