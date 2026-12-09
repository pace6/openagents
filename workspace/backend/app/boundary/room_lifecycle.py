"""Bind Room lifecycle operations to their raw and trusted request entries."""

import logging

from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected
from app.event_context import EventContext
from app.boundary.event_access import authorize_event

from app.business.access import Principal
from app.business.room_lifecycle import RoomLifecycleRejected, RoomTransferAuditFailed
from app.business.rooms import RoomCreation, RoomLifecycleEvent, RoomLifecycleKind, RoomLifecyclePort, RoomTransferStatus


logger = logging.getLogger(__name__)
_rooms: RoomLifecyclePort


def bind_room_lifecycle(operations: RoomLifecyclePort, open_scope):
    global _rooms, _open_scope
    _rooms = operations
    _open_scope = open_scope


def check_room_create(db, workspace_id: str, person: Principal, request: RoomCreation) -> RoomCreation:
    with _open_scope(db, workspace_id):
        return _rooms.check_room_create(person, request)


def _change(event):
    return RoomLifecycleEvent(
        event.id, event.network, RoomLifecycleKind(event.type), event.source, event.target,
        event.timestamp, event.payload, event.metadata, getattr(event.visibility, "value", event.visibility),
    )


def _context(event, workspace, db, token):
    return EventContext(
        network_id=str(workspace.id), agent_address=event.source, db=db, workspace=workspace, token=token,
    )


async def post_room_lifecycle(event, context):
    if authorize_event(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    change = _change(event)
    with _open_scope(context.extra["db"], change.network_id):
        try:
            if change.type == RoomLifecycleKind.CREATE:
                return _rooms.create_room(change)
            if change.type == RoomLifecycleKind.TRANSFER:
                return _rooms.record_transfer(change)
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
    if authorize_event(event, _context(event, workspace, db, token)) is None:
        return None
    with _open_scope(db, event.network):
        try:
            return _rooms.stage_create_room(_change(event))
        except RoomLifecycleRejected:
            return None


def stage_transfer_room(db, workspace, room, previous_owner, new_owner, event):
    with _open_scope(db, str(workspace.id), parent_owns_commit=True):
        audit = authorize_event(event, _context(event, workspace, db, workspace.password_hash))
        try:
            return _rooms.stage_transfer_room(
                room.id, previous_owner, new_owner, _change(audit) if audit is not None else None,
            )
        except RoomTransferAuditFailed:
            logger.warning("thread_access: transfer event failed for %s", room.name, exc_info=True)
            return RoomTransferStatus.STAGED
