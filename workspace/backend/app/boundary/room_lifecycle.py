"""Bind Room lifecycle operations to their raw and trusted request entries."""

import asyncio
import logging

from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected, PipelineContext

from app.business.room_lifecycle import RoomLifecycleRejected, RoomTransferAuditFailed
from app.business.rooms import RoomCreation, RoomLifecycleEvent, RoomLifecycleKind, RoomLifecyclePort, RoomTransferStatus
from app.mods.auth import AuthMod


logger = logging.getLogger(__name__)
_rooms: RoomLifecyclePort


def bind_room_lifecycle(operations: RoomLifecyclePort, open_scope):
    global _rooms, _open_scope
    _rooms = operations
    _open_scope = open_scope


def _change(event):
    return RoomLifecycleEvent(
        event.id, event.network, RoomLifecycleKind(event.type), event.source, event.target,
        event.timestamp, event.payload, event.metadata, getattr(event.visibility, "value", event.visibility),
    )


def _context(event, workspace, db, token):
    return PipelineContext(
        network_id=str(workspace.id), agent_address=event.source, db=db, workspace=workspace, token=token,
    )


async def post_room_lifecycle(event, context):
    if await AuthMod().process(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    change = _change(event)
    with _open_scope(context.extra["db"], change.network_id):
        try:
            if change.type == RoomLifecycleKind.CREATE:
                return _rooms.create_room(change)
            token = context.extra.get("token")
            bearer = context.extra.get("bearer_token")
            if change.type == RoomLifecycleKind.ADD:
                return _rooms.add_member(change, token, bearer)
            return _rooms.remove_member(change, token, bearer)
        except RoomLifecycleRejected as exc:
            if str(exc) == "session_revoked":
                raise
            raise EventRejected("workspace_mod", str(exc)) from exc


def stage_trusted_room(db, workspace, *, token, source: str, creation: RoomCreation, metadata: dict | None = None):
    """Stage the room and its event in the trusted parent's current transaction."""
    event = Event(type=RoomLifecycleKind.CREATE, source=source, target="core", payload=creation, metadata=metadata or {})
    if asyncio.run(AuthMod().process(event, _context(event, workspace, db, token))) is None:
        return None
    with _open_scope(db, event.network):
        try:
            return _rooms.stage_create_room(_change(event))
        except RoomLifecycleRejected:
            return None


def stage_transfer_room(db, workspace, room, previous_owner, new_owner, event):
    with _open_scope(db, str(workspace.id), parent_owns_commit=True):
        audit = asyncio.run(AuthMod().process(event, _context(event, workspace, db, workspace.password_hash)))
        try:
            return _rooms.stage_transfer_room(
                room.id, previous_owner, new_owner, _change(audit) if audit is not None else None,
            )
        except RoomTransferAuditFailed:
            logger.warning("thread_access: transfer event failed for %s", room.name, exc_info=True)
            return RoomTransferStatus.STAGED
