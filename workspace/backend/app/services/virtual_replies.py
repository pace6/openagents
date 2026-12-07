"""Relay an assigned bot's virtual-room posts to its owner's private chat."""

import json

from fastapi import HTTPException

from app import cache
from app.services import virtual_rooms as rooms
from app.services.event_store import DirectPair, EventMatch, EventStore, Projection, ReplyTo, Service, Whole
from app.services.reply_rule import is_no_reply


def _check_files(db, workspace, owner, attachments):
    from app.models import FileRecord
    from app.services.access_model import Principal, can_read_file, role_for_email

    principal = Principal("human", email=owner, role=role_for_email(db, workspace, owner), workspace_id=str(workspace.id))
    for attachment in attachments:
        file_id = (attachment.get("fileId") or attachment.get("file_id")) if isinstance(attachment, dict) else None
        record = db.get(FileRecord, file_id) if file_id else None
        if (record is None or str(record.workspace_id) != str(workspace.id) or record.status != "active"
                or not can_read_file(db, str(workspace.id), principal, record)):
            raise HTTPException(403, "The recipient cannot open an attachment")


async def deliver(db, workspace, event, *, only_if_unanswered=False):
    """Return the wire receipt and any new DM snapshot to notify about."""
    from app.services.message_staging import stage_message

    wid = str(workspace.id)
    target, bot = event.target, event.source.removeprefix("openagents:")
    if not event.source.startswith("openagents:") or event.type != "workspace.message.posted":
        raise HTTPException(403, "Reserved room name")
    store = EventStore(db, wid, Service())
    fingerprint = event.metadata.get("_delivery_hash")
    if fingerprint:
        prior = store.virtual_receipt(target, bot, event.id)
        if prior is not None:
            if prior != fingerprint:
                raise HTTPException(409, "Idempotency key already used for a different message")
            return {"id": event.id}, None
    room, _ = store.virtual_source(target.removeprefix("channel/"), bot, lock=True)
    if room is None:
        raise HTTPException(410, "Room no longer exists")
    if only_if_unanswered and (room.answered or store.read_events(
        DirectPair(event.source, f"human:{room.owner}"), Whole(),
        EventMatch(type="workspace.message.posted", source=event.source, relation=ReplyTo(room.note)),
        Projection.EXISTS,
    )):
        db.rollback()
        return {"id": event.id}, None
    payload = event.payload or {}
    kind = payload.get("message_type") or "chat"
    silent = is_no_reply(payload.get("content")) and not payload.get("attachments")
    progress = kind in ("thinking", "status", "todos", "artifact", "approval")
    if silent or progress:
        if silent and fingerprint:
            store.save_virtual_receipt(room, event.id, fingerprint)
        if rooms.touch(wid, room, answered=silent) is None:
            db.rollback()
            raise HTTPException(410, "Room no longer exists")
        db.commit()
        return {"id": event.id}, None

    _check_files(db, workspace, room.owner, payload.get("attachments") or [])
    if room.expires <= rooms.now_ms():
        db.rollback()
        raise HTTPException(410, "Room no longer exists")
    event.target = f"human:{room.owner}"
    event.visibility = "direct"
    event.metadata = {
        **{key: value for key, value in event.metadata.items() if key in ("_delivery_hash", "status_kind", "model")},
        "target_agents": ["__no_response__"], "in_reply_to": room.note,
    }
    result = await stage_message(event, workspace, db, token=workspace.password_hash, item=room.note)
    stored = {"id": result.id, "type": result.type, "source": result.source, "payload": result.payload,
              "metadata_": result.metadata, "timestamp": result.timestamp, "visibility": "channel"}
    failed = room.confirm_on_completion and result.metadata.get("status_kind") in ("failed", "error")
    db.commit()
    rooms.finish_activity(db, wid, room, {"event": stored}, answered=True, close=failed)
    dm = {"id": result.id, "type": result.type, "source": result.source, "target": result.target,
          "payload": result.payload, "metadata": result.metadata, "timestamp": result.timestamp,
          "visibility": "direct"}
    cache.publish_event(f"ws:{wid}:events", json.dumps(dm, default=str).encode())
    return dm, dm
