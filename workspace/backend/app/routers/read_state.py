# -*- coding: utf-8 -*-
"""
Read state — a signed-in person's read markers, shared by all their devices.

GET  /v1/read-state    The caller's markers ({session_id: read_at_ms})
GET  /v1/read-state/readers?session=<room or dm:…>
                       How far the others have read one room or one of the
                       caller's own direct chats ({email: read_at_ms}):
                       read receipts (Pixel Team #155)
POST /v1/read-state    Move markers forward; other devices see the change
                       through discovery / DM listing and the event stream
                       (`workspace.read_state.updated`)
"""

from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Header, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.boundary.conversations import conversation_reads
from app.response import ResponseCode, json_response, success_response
from app.routers.network import _resolve_workspace, _verify_workspace_access
from app.services import read_state

# Synchronous SQLAlchemy sessions: keep handlers as `def` (threadpool).
router = APIRouter(prefix="/v1", tags=["Read state"])


def _authorize(db, network, x_workspace_token, authorization):
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return None, None, json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return None, None, json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    from app.services.visibility import resolve_viewer
    return workspace, resolve_viewer(db, workspace, x_workspace_token, authorization), None


@router.get("/read-state")
def get_read_state(
    network: str = Query(...),
    since: Optional[int] = Query(None, ge=0, description="Only markers changed after this server time (ms)"),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace, viewer, error = _authorize(db, network, x_workspace_token, authorization)
    if error is not None:
        return error
    email = read_state.person_email(viewer)
    markers = read_state.stored_markers(db, workspace.id, email, since=since) if email else {}
    if email:
        from app.services.visibility import hidden_channel_names
        hidden = hidden_channel_names(db, str(workspace.id), viewer)
        markers = {k: v for k, v in markers.items() if k not in hidden}
    return success_response({"markers": markers, "server_time": read_state.now_ms(), "persisted": bool(email)})


@router.post("/read-state")
def update_read_state(
    network: str = Body(...),
    markers: Any = Body(..., description="{session_id: read_at_ms, or null for server now}"),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace, viewer, error = _authorize(db, network, x_workspace_token, authorization)
    if error is not None:
        return error
    try:
        updates = read_state.parse_marker_updates(markers)
    except ValueError as e:
        return json_response(ResponseCode.BAD_REQUEST, str(e))
    email = read_state.person_email(viewer)
    if not email:
        # Token-only callers have no person to remember the read for; their
        # local markers keep working exactly as before.
        return success_response({"markers": {}, "updated": [], "persisted": False})
    from app.services.visibility import hidden_channel_names
    hidden = hidden_channel_names(db, str(workspace.id), viewer)
    updates = {k: v for k, v in updates.items() if k not in hidden}
    if not updates:
        return success_response({"markers": {}, "updated": [], "persisted": True})
    with conversation_reads(db, workspace.id) as reads:
        effective, changed = reads.mark_read(email, updates)
    return success_response({"markers": effective, "updated": sorted(changed), "persisted": True})


@router.get("/read-state/readers")
def get_readers(
    network: str = Query(...),
    session: str = Query(..., min_length=1, max_length=300),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Read receipts (Pixel Team #155): {email: read_at_ms} of the people who
    have read this room, or the other side of the caller's own direct chat,
    the caller left out. A room answers only to someone who may read it; a
    direct chat only to one of its two people. Bots keep no read marker."""
    workspace, viewer, error = _authorize(db, network, x_workspace_token, authorization)
    if error is not None:
        return error
    email = read_state.person_email(viewer)
    if not email:
        return json_response(ResponseCode.FORBIDDEN, "Sign in to see who has read this")
    only = None
    if session.startswith("dm:"):
        pair = session[3:].split(",")
        mine = f"human:{email}"
        if len(pair) != 2 or mine not in pair:
            return json_response(ResponseCode.NOT_FOUND, "Conversation not found")
        other = pair[1] if pair[0] == mine else pair[0]
        only = [other[len("human:"):]] if other.startswith("human:") else []
    else:
        from sqlalchemy import select
        from app.models import Channel
        from app.services.access_model import can_view_channel
        room = db.execute(select(Channel).where(
            Channel.workspace_id == workspace.id, Channel.name == session, Channel.status != "deleted")).scalar_one_or_none()
        if room is None or not can_view_channel(db, workspace.id, viewer, room):
            return json_response(ResponseCode.NOT_FOUND, "Thread not found")
    return success_response({"readers": read_state.readers_of(db, workspace.id, session, but=email, only=only)})
