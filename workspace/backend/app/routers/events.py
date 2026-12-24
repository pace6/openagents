# -*- coding: utf-8 -*-
"""
ONM Event endpoints — the core of the event-native API.

POST /v1/events    Receive a Workspace event
GET  /v1/events    Poll events (filter by after, target, channel, type)
"""

import asyncio
import contextvars
import hashlib
import json as _json
import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import cache
from app.boundary.conversations import (
    conversation_reads, post_direct_event,
)
from app.boundary.event_tasks import schedule_deferred_routing, schedule_message_followups
from app.boundary.event_posting import (
    EventPostRefused, SendEventRequest, _extract_bearer, post_http_room_message, post_non_message_event,
    prepare_event_post, scrub_if_guest_agent,
)
from app.boundary.poll_cache import cached_poll
from app.boundary.message_recall import delete_bot_message as delete_workspace_bot_message
from app.boundary.message_recall import recall_message as recall_workspace_message
from app.business.message_recall import RecallRefused
from app.business.use_cases.delete_bot_message import DeleteRefused
from app.business.direct_messages import (
    COMPLETED_STATUS_KINDS, FAILED_STATUS_KINDS,
    DeliveryConflict, DirectMessageRejected, structured_status_kind,
)
from app.boundary.network_events import poll_network_events
from app.business.conversations import AppendedMessage, AssistantHistory, AssistantTimeline, Poll, RoomHidden
from app.business.room_post_rules import InvalidMessageTarget
from app.database import SessionLocal, get_db
from app.models import Node, Workspace
from app.response import ResponseCode, json_response, success_response
from app.routers.network import _verify_workspace_access, _workspace_filter
from app.services.event_delivery import (
    event_payload, publish_event_snapshot,
)
from app.services.event_store import _dm_addresses
from app.services.read_state import stream_allows as read_state_stream_allows
from openagents.core.onm_mods import EventRejected

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Events"])

# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

# The limited connection (Node) a poll was served for, if any; see poll_events.
_SCOPED_POLL: contextvars.ContextVar = contextvars.ContextVar("scoped_poll", default=None)


def _resolve_and_auth_cached(db, network, token, authorization):
    """Resolve a workspace id and authorize the caller, serving the
    workspace-token path from Redis so the hot poll path never touches
    Postgres when the client is already at head.

    Returns ``(workspace_id, error_response, legacy_machine, workspace)``.
    legacy_machine is true only for a verified machine token without a bearer
    or agent identity. Device credentials are revalidated in the DB on each poll.
    Retain a freshly loaded workspace for principal resolution
    so device-token and human cache misses do not load it a second time.

    Only the workspace-token path (the one agents use, `token ==
    password_hash`) is cache-served. Bearer/collaborator auth, cache misses,
    and token mismatches fall through to the DB and repopulate the cache.
    We store a SHA-256 of the token (not the token itself) and a short TTL so
    a rotated/revoked token is honored within the window; freshness of *events*
    is unaffected because the head/at-head caches are still invalidated on every
    post.
    """
    from app.services.access_model import get_request_agent_name
    machine_only = not authorization and not get_request_agent_name()
    ck = "v1ws:resolve:" + hashlib.sha1(network.encode("utf-8")).hexdigest()
    cached = cache.get_bytes(ck)
    if cached is not None:
        try:
            meta = _json.loads(cached)
        except Exception:
            meta = None
        if meta and meta.get("id"):
            ph_sha = meta.get("ph_sha")
            if ph_sha is None:
                # Public workspace (no password) — token path grants access.
                return meta["id"], None, False, None
            if token and hashlib.sha256(token.encode("utf-8")).hexdigest() == ph_sha:
                return meta["id"], None, machine_only, None
            # token missing/mismatch → fall through for bearer/collaborator auth

    if machine_only and token:
        # Device credentials are checked live on every poll. Resolve their
        # workspace and validate the credential in one query instead of loading
        # a Workspace (plus collaborators) and looking up the device twice.
        # Identified agents and people still take full principal resolution.
        device_workspace_id = db.execute(
            select(Node.workspace_id)
            .join(Workspace, Workspace.id == Node.workspace_id)
            .where(Node.token == token, _workspace_filter(network), Workspace.status != "deleted",
                   Node.scope_channel.is_(None))
        ).scalar_one_or_none()
        if device_workspace_id is not None:
            return str(device_workspace_id), None, True, None

    workspace = db.execute(
        select(Workspace).where(_workspace_filter(network))
    ).scalar_one_or_none()
    if not workspace:
        return None, json_response(ResponseCode.NOT_FOUND, "Network not found"), False, None
    if not _verify_workspace_access(workspace, token, authorization):
        return None, json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials"), False, None

    ph = workspace.password_hash
    meta = {
        "id": str(workspace.id),
        "ph_sha": hashlib.sha256(ph.encode("utf-8")).hexdigest() if ph else None,
    }
    try:
        cache.set_bytes(ck, _json.dumps(meta).encode("utf-8"), ttl_seconds=30.0)
    except Exception:
        pass
    return str(workspace.id), None, bool(machine_only and ph and token == ph), workspace


# ---------------------------------------------------------------------------
# POST /v1/events — authorize and dispatch an event
# ---------------------------------------------------------------------------

def _dm_viewer_scope(viewer) -> Optional[str]:
    """The identity DM privacy filters on, or None when it does not apply.

    Applies to people (signed in, or an anonymous visitor of an open
    workspace — who may see only unattributed DMs) and to identified agents
    (their own DMs and their owner's). Machines without identity keep full read.
    """
    kind = getattr(viewer, "kind", None)
    if kind == "human":
        return viewer.email or "anonymous"
    if kind == "agent" and getattr(viewer, "agent_name", None):
        return "agent:" + viewer.agent_name
    return None


@router.get("/events/delivery-capabilities")
def delivery_capabilities():
    return success_response({"idempotent_messages": True})


@router.post("/events")
def send_event(
    body: SendEventRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """
    Authorize and route the event to its Workspace operation.

    Deliberately a `def` handler (threadpool): the operations' DB writes,
    pool-checkout waits, and the sync LLM routing call must never run on
    the event loop.
    """
    if not body.network:
        return json_response(ResponseCode.BAD_REQUEST, "Missing required field: network")

    if body.type == "workspace.thread.collaboration.updated":
        return json_response(ResponseCode.FORBIDDEN, "Use the thread collaboration settings endpoint")

    # Resolve workspace
    if body.type == "workspace.message.recalled":
        return json_response(ResponseCode.FORBIDDEN, "Use the message recall endpoint")

    workspace = db.execute(
        select(Workspace).where(_workspace_filter(body.network))
    ).scalar_one_or_none()

    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    from app.services import virtual_rooms
    if virtual_rooms.is_virtual_target(body.target):
        from app.boundary.virtual_replies import post_from_connector
        return post_from_connector(db, workspace, body, x_workspace_token, authorization, background_tasks)

    try:
        event, context, preview_url = prepare_event_post(body, db, workspace, x_workspace_token, authorization)
    except EventPostRefused as exc:
        return json_response(exc.code, str(exc))

    if event.type == "workspace.message.posted" and event.target.startswith(("human:", "openagents:")):
        return _post_http_direct_message(event, context, background_tasks, body.idempotency_key)
    if event.type == "workspace.message.posted":
        return post_http_room_message(event, context, background_tasks, body.idempotency_key, preview_url)

    if body.idempotency_key:
        return json_response(ResponseCode.BAD_REQUEST, "Idempotency keys are supported only for messages")
    return post_non_message_event(event, context, background_tasks, publish=publish_event_snapshot)


def _post_http_direct_message(event, context, background_tasks, key):
    item = event.metadata.get("in_reply_to")
    status = structured_status_kind(event.payload, event.metadata)
    correlated = (event.source.startswith("openagents:") and isinstance(item, str)
                  and status in COMPLETED_STATUS_KINDS | FAILED_STATUS_KINDS)
    try:
        result = asyncio.run(post_direct_event(
            event, context, key=key, item=item if correlated else None,
            schedule=background_tasks.add_task,
        ))
    except DeliveryConflict as exc:
        return json_response(ResponseCode.CONFLICT, str(exc))
    except InvalidMessageTarget as exc:
        return json_response(ResponseCode.UNPROCESSABLE_ENTITY, str(exc))
    except DirectMessageRejected as exc:
        return json_response(ResponseCode.UNAUTHORIZED, str(exc))
    except EventRejected as exc:
        reason = exc.reason or "rejected"
        if key and reason == "rejected by guard":
            reason = "Invalid workspace credentials"
        code = ResponseCode.FORBIDDEN if "forbidden" in reason or "locked" in reason else ResponseCode.UNAUTHORIZED
        return json_response(code, reason)

    snapshot = event_payload(result.message)
    if isinstance(result, AppendedMessage):
        # Register on the request's async background queue after the commit
        # has queued its sync notification and feed effects.
        workspace_id = result.message.network_id
        schedule_deferred_routing(background_tasks, workspace_id, snapshot)
        schedule_message_followups(background_tasks, workspace_id, snapshot)
    response = {k: v for k, v in snapshot.items() if k != "visibility"}
    return scrub_if_guest_agent(
        context.extra["db"], context.extra["workspace"], result.message.source, success_response(response),
    )


@router.post("/events/{event_id}/recall")
def recall_message(
    event_id: str, network: str, db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None),
):
    """Withdraw only the sender's unassigned human message; never cancel agent work."""
    from fastapi import HTTPException
    from app.boundary.access import resolve_viewer

    workspace = db.execute(select(Workspace).where(_workspace_filter(network))).scalar_one_or_none()
    if not workspace or not _verify_workspace_access(workspace, x_workspace_token, authorization):
        raise HTTPException(403, "No access to this workspace")
    viewer = resolve_viewer(db, workspace, x_workspace_token, authorization)
    try:
        result = recall_workspace_message(db, str(workspace.id), viewer, event_id)
    except RecallRefused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return success_response({"message_id": result.message_id, "recalled": True})


@router.delete("/events/{event_id}")
def delete_bot_message(
    event_id: str, network: str, db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None),
):
    """Delete a message that the signed-in person's own bot posted in a room, whatever its kind."""
    from fastapi import HTTPException
    from app.boundary.access import resolve_viewer

    workspace = db.execute(select(Workspace).where(_workspace_filter(network))).scalar_one_or_none()
    if not workspace or not _verify_workspace_access(workspace, x_workspace_token, authorization):
        raise HTTPException(403, "No access to this workspace")
    viewer = resolve_viewer(db, workspace, x_workspace_token, authorization)
    try:
        result = delete_workspace_bot_message(db, str(workspace.id), viewer, event_id)
    except DeleteRefused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return success_response({"message_id": result.message_id, "deleted": True})



class AssistantNoteRequest(BaseModel):
    agent: str = Field(min_length=1, max_length=100)
    note: str = Field(min_length=1, max_length=4000)


def _note_viewer(db, network, token, authorization):
    from fastapi import HTTPException
    from app.boundary.access import resolve_viewer

    workspace = db.scalar(select(Workspace).where(_workspace_filter(network)))
    if workspace is None or not _verify_workspace_access(workspace, token, authorization):
        raise HTTPException(403, "No access to this workspace")
    return workspace, resolve_viewer(db, workspace, token, authorization)


@router.get("/events/{event_id}/assistant")
def list_assistants(
    event_id: str, network: str, db: Session = Depends(get_db, scope="function"),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None),
):
    from fastapi import HTTPException

    from app.boundary.assistant_notes import assistant_notes
    from app.business.assistant_notes import AssistantNoteRefused

    workspace, viewer = _note_viewer(db, network, x_workspace_token, authorization)
    try:
        with assistant_notes(db, workspace.id) as notes:
            candidates = notes.assistant_candidates(viewer, event_id)
    except AssistantNoteRefused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return success_response({"bots": [
        {"name": agent.agent_name, "display_name": agent.display_name or agent.agent_name} for agent in candidates
    ]})


@router.post("/events/{event_id}/assistant")
def send_assistant_note(
    event_id: str, network: str, body: AssistantNoteRequest, background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None),
):
    from fastapi import HTTPException

    from app.boundary.assistant_notes import assistant_notes
    from app.business.assistant_notes import ASSISTANTS, AssistantNoteRefused
    from app.services.virtual_rooms import publish_snapshot

    workspace, viewer = _note_viewer(db, network, x_workspace_token, authorization)
    try:
        with assistant_notes(db, workspace.id, schedule=background_tasks.add_task) as notes:
            source = notes.hand_to_assistant(viewer, event_id, body.agent, body.note)
    except AssistantNoteRefused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    publish_snapshot(source.network_id, event_payload(source))
    return success_response({"assistant_agents": source.metadata[ASSISTANTS]})


class RoutingChoiceRequest(BaseModel):
    agent: Optional[str] = None  # null dismisses the pending request
    reclassify: bool = False  # Explicit sender action on a human-directed message.


@router.post("/events/{event_id}/routing")
def resolve_routing_choice(
    event_id: str,
    body: RoutingChoiceRequest,
    network: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Only the original sender can assign/dismiss their pending message (business/routing_choice.py)."""
    from fastapi import HTTPException
    from app.boundary.access import resolve_viewer
    from app.boundary.routing_choice import resolve_routing_choice as resolve
    from app.business.routing_choice import RefusalKind, RoutingChoiceRefused

    workspace = db.execute(select(Workspace).where(_workspace_filter(network))).scalar_one_or_none()
    if not workspace or not _verify_workspace_access(workspace, x_workspace_token, authorization):
        raise HTTPException(403, "No access to this workspace")
    viewer = resolve_viewer(db, workspace, x_workspace_token, authorization)
    if viewer.kind != "human" or not viewer.email:
        raise HTTPException(403, "Sign in as the message sender")
    try:
        choice = resolve(db, workspace.id, viewer, event_id, body.agent, reclassify=body.reclassify,
                         token=x_workspace_token, bearer=_extract_bearer(authorization),
                         defer=background_tasks.add_task)
    except RoutingChoiceRefused as exc:
        status = {RefusalKind.NOT_FOUND: 404, RefusalKind.CONFLICT: 409}.get(exc.kind, 403)
        raise HTTPException(status, exc.reason) from exc
    except EventRejected as exc:
        raise HTTPException(403, exc.reason or "Could not assign this request") from exc
    return success_response(choice)


# ---------------------------------------------------------------------------
# GET /v1/events — poll events
# ---------------------------------------------------------------------------

@router.get("/events")
def poll_events(
    network: str = Query(..., description="Network (workspace) ID or slug"),
    after: Optional[str] = Query(None, description="Return events after this event ID"),
    before: Optional[str] = Query(None, description="Return events before this event ID"),
    target: Optional[str] = Query(None, description="Filter by target address"),
    channel: Optional[str] = Query(None, description="Filter by channel name"),
    type: Optional[str] = Query(None, description="Filter by event type prefix"),
    target_agents: Optional[str] = Query(None, description="Filter to events whose metadata.target_agents includes this agent."),
    conversation: Optional[str] = Query(None, description="Filter to DM conversation between two agents (comma-separated addresses)"),
    search: Optional[str] = Query(None, description="Search message content (case-insensitive)"),
    member: Optional[str] = Query(None, description="Filter to channels where this agent is a member"),
    exclude_message_types: Optional[str] = Query(None, description="Comma-separated payload.message_type values to exclude (e.g. 'thinking,status,todos'). Events without a message_type are always kept."),
    sort: Optional[str] = Query(None, description="Sort order: 'asc' (default) or 'desc'"),
    limit: int = Query(50, ge=1, le=500, description="Max events to return"),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """
    Poll events from the network.

    Supports filtering by target, channel, type, and cursor-based pagination
    using the `after` parameter (event ID — events are sorted by timestamp).
    """
    token = _SCOPED_POLL.set(None)
    try:
        response = _poll_events_impl(network=network, after=after, before=before, target=target, channel=channel, type=type, target_agents=target_agents, conversation=conversation, search=search, member=member, exclude_message_types=exclude_message_types, sort=sort, limit=limit, db=db, x_workspace_token=x_workspace_token, authorization=authorization)
        scoped = _SCOPED_POLL.get()
    finally:
        _SCOPED_POLL.reset(token)
    if scoped is not None:
        from app.services.room_agents import scrub_for_scoped
        response = scrub_for_scoped(response, scoped)
    return response


def _poll_events_impl(
    network: str = Query(..., description="Network (workspace) ID or slug"),
    after: Optional[str] = Query(None, description="Return events after this event ID"),
    before: Optional[str] = Query(None, description="Return events before this event ID"),
    target: Optional[str] = Query(None, description="Filter by target address"),
    channel: Optional[str] = Query(None, description="Filter by channel name"),
    type: Optional[str] = Query(None, description="Filter by event type prefix"),
    target_agents: Optional[str] = Query(None, description="Filter to events whose metadata.target_agents includes this agent."),
    conversation: Optional[str] = Query(None, description="Filter to DM conversation between two agents (comma-separated addresses)"),
    search: Optional[str] = Query(None, description="Search message content (case-insensitive)"),
    member: Optional[str] = Query(None, description="Filter to channels where this agent is a member"),
    exclude_message_types: Optional[str] = Query(None, description="Comma-separated payload.message_type values to exclude (e.g. 'thinking,status,todos'). Events without a message_type are always kept."),
    sort: Optional[str] = Query(None, description="Sort order: 'asc' (default) or 'desc'"),
    limit: int = Query(50, ge=1, le=500, description="Max events to return"),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """
    Poll events from the network.

    Supports filtering by target, channel, type, and cursor-based pagination
    using the `after` parameter (event ID — events are sorted by timestamp).
    """
    # Resolve workspace + authorize. Served from Redis for the workspace-token
    # path so an at-head poll (the common idle case) never checks out a Postgres
    # connection — the DB `SELECT workspace` used to run on every poll, before
    # the cache, so even a cached-empty response cost a pooled connection.
    workspace_id, err, legacy_machine, resolved_workspace = _resolve_and_auth_cached(db, network, x_workspace_token, authorization)
    if err is not None:
        # OpenAgents Share: an agent a guest brought into a jam holds a
        # limited connection. It reads only its thread (and its own control
        # events), with people's addresses hidden (the wrapper scrubs them).
        from app.services.room_agents import scoped_poll_node
        scoped = scoped_poll_node(db, network, x_workspace_token, authorization)
        if scoped is None:
            return err
        _SCOPED_POLL.set(scoped)
        workspace_id, legacy_machine, resolved_workspace = str(scoped.workspace_id), True, None
        if not ((type or "").startswith("workspace.agent.control") and target == f"openagents:{scoped.scope_agent}"):
            channel, target = scoped.scope_channel, None
        conversation, member, search = None, None, None

    # v1.1 visibility: people do not read private threads they are not in.
    # Machines (token-only callers: agents, daemons) are exempt. Deny a
    # single-thread read up front; for cross-thread reads exclude the hidden
    # targets and key the poll cache on the hidden set (below).
    from app.boundary.access import resolve_viewer
    from app.services.visibility import hidden_channel_targets
    from app.services.access_model import Principal, get_request_agent_name
    viewer = (Principal("machine", workspace_id=workspace_id,
                        agent_name=get_request_agent_name() if _SCOPED_POLL.get() is None else None) if legacy_machine else
              resolve_viewer(db, resolved_workspace if resolved_workspace is not None else str(workspace_id),
                             x_workspace_token, authorization))
    from app.services.virtual_rooms import CONTEXT_AFTER, CONTEXT_BEFORE, is_virtual_target
    room_target = f"channel/{channel}" if channel else target
    if is_virtual_target(room_target):
        if not viewer.agent_name or viewer.kind == "human" or _SCOPED_POLL.get() is not None:
            return json_response(ResponseCode.NOT_FOUND, "Room not found")
        room_name = room_target.removeprefix("channel/")
        with conversation_reads(db, workspace_id, viewer=viewer, as_agent=True) as reads:
            page = reads.read_room(AssistantHistory(room_name, CONTEXT_BEFORE, CONTEXT_AFTER),
                                   assistant_page=AssistantTimeline(after, before, sort, limit))
        if page is None:
            return json_response(ResponseCode.NOT_FOUND, "Room not found")
        return success_response({"events": [event_payload(row) for row in page.rows], "has_more": page.scanned_more})
    hidden_targets = hidden_channel_targets(db, workspace_id, viewer) if viewer.is_human else set()
    dm_scope = _dm_viewer_scope(viewer)
    query = Poll(channel, target, conversation, member, after, before, sort, limit, type,
                 search, exclude_message_types, hidden_targets, _dm_addresses(viewer) if dm_scope else None)

    def load_response():
        if target_agents or conversation or channel or (target and target.startswith("channel/")):
            with conversation_reads(db, workspace_id, viewer=viewer) as reads:
                if target_agents:
                    page = reads.take_inbox(target_agents, query)
                elif conversation:
                    page = reads.read_dm(query)
                else:
                    page = reads.read_room(query)
        else:
            page = poll_network_events(db, workspace_id, viewer, query)
        if page.empty_membership:
            return success_response({"events": [], "has_more": False})
        if page.invalid_conversation:
            return json_response(ResponseCode.BAD_REQUEST, "conversation must be two comma-separated addresses")

        response_data = {
            "events": [event_payload(row) for row in page.rows],
            "has_more": page.has_more,
            "oldest_id": page.oldest_id,
            "newest_id": page.newest_id,
        }
        if target_agents:
            response_data["next_cursor"] = page.next_cursor
        if not search and not conversation:
            from app.composing import has_any_composing

            if has_any_composing(workspace_id):
                response_data["composing"] = True
        return success_response(response_data)

    try:
        return cached_poll(workspace_id, query, target_agents, dm_scope, load_response)
    except RoomHidden as exc:
        return json_response(ResponseCode.FORBIDDEN, str(exc))


# ---------------------------------------------------------------------------
# GET /v1/events/conversations — discover agent-to-agent DM conversations
# ---------------------------------------------------------------------------

@router.get("/events/conversations")
def list_conversations(
    network: str = Query(..., description="Network (workspace) ID or slug"),
    agent: Optional[str] = Query(None, description="Filter to conversations involving this agent"),
    limit: int = Query(20, ge=1, le=100),
    read_at: Optional[str] = Query(None, max_length=32768, description="JSON map of DM session IDs to last-read timestamps"),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """
    List active agent-to-agent DM conversations.

    Returns distinct conversation pairs with their latest message,
    ordered by most recent activity.
    """
    workspace = db.execute(
        select(Workspace).where(_workspace_filter(network))
    ).scalar_one_or_none()

    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    try:
        read_markers = _json.loads(read_at) if read_at else {}
        if not isinstance(read_markers, dict) or any(
            not isinstance(key, str) or not key.startswith("dm:")
            or type(value) is not int or value < 0 or value > 9007199254740991
            for key, value in read_markers.items()
        ):
            raise ValueError()
    except (ValueError, TypeError):
        return json_response(ResponseCode.BAD_REQUEST, "Invalid DM read markers")

    from app.boundary.access import resolve_viewer
    from app.boundary.conversations import direct_chats, dm_viewer
    from app.business.direct_chats import ConversationsWarming
    viewer = resolve_viewer(db, workspace, x_workspace_token, authorization)
    try:
        with direct_chats(db, workspace.id) as chats:
            listed = chats.list_conversations(dm_viewer(viewer), read_markers, agent=agent, limit=limit)
    except ConversationsWarming as exc:
        # The operation's rollback released authentication's transaction; never
        # queue a DB connection behind a slow history rebuild.
        from fastapi import HTTPException
        raise HTTPException(503, str(exc), headers={"Retry-After": "5"}) from exc
    conversations = [{
        "agents": list(row.agents),
        "pinned": row.pinned,
        "starred": row.starred,
        "last_message": {
            "content": row.preview.content,
            "sender": row.preview.sender,
            "timestamp": row.preview.timestamp,
        },
        "message_count": row.message_count,
        "unread_count": row.unread_count,
        "read_at": row.read_at,
    } for row in listed.conversations]
    return success_response({"conversations": conversations})


# ---------------------------------------------------------------------------
# GET /v1/events/latest-per-channel — bulk thread preview endpoint
# ---------------------------------------------------------------------------

@router.get("/events/latest-per-channel")
def latest_per_channel(
    network: str = Query(..., description="Network (workspace) ID or slug"),
    type: Optional[str] = Query("workspace.message", description="Event type prefix to filter"),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """
    Return the most recent event per channel in a single query.

    Replaces N separate pollEvents calls for thread list previews.
    Uses indexed per-target lookups on PostgreSQL, with a SQLite fallback.
    """
    workspace = db.execute(
        select(Workspace).where(_workspace_filter(network))
    ).scalar_one_or_none()

    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    # No response cache here.
    from app.boundary.access import resolve_viewer
    from app.boundary.conversations import dm_viewer, room_list

    viewer = resolve_viewer(db, workspace, x_workspace_token, authorization)
    with room_list(db, workspace.id) as rooms:
        previews = rooms.read_room_previews(viewer, type, dm_viewer(viewer).addresses)

    channels = {}
    for channel_name, row in previews.items():
        channels[channel_name] = {
            "id": row.id,
            "type": row.type,
            "source": row.source,
            "target": row.target,
            "payload": row.payload,
            "metadata": row.metadata,
            "timestamp": row.timestamp,
            "visibility": row.visibility,
        }

    return success_response({"channels": channels})


# ---------------------------------------------------------------------------
# Per-event visibility (shared by the stream; mirrors the SQL filters above)
# ---------------------------------------------------------------------------

def _event_visible_to(event: dict, viewer_email: Optional[str], hidden_channels) -> bool:
    """Apply the same channel and direct-message visibility rules as the event store.

    Events published without a `visibility` field (some producers omit it)
    are treated as direct when they do not target a channel — the safe side.
    """
    target = str(event.get("target") or "")
    from app.services.virtual_rooms import is_virtual_target
    if is_virtual_target(target):
        return False
    if target.startswith("channel/"):
        return target[len("channel/"):] not in hidden_channels
    if str(event.get("type") or "").startswith("network.channel."):
        # Thread lifecycle events (create / update / …) name the thread in
        # the payload; a private thread's creation must not leak either.
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        name = payload.get("name") or payload.get("channel") or payload.get("channel_name")
        if isinstance(name, str) and name.startswith("channel/"):
            name = name[len("channel/"):]
        if name and name in hidden_channels:
            return False
    vis = event.get("visibility")
    if vis not in (None, "", "direct"):
        return True
    source = str(event.get("source") or "")
    from app.business.direct_chats import dm_pair_visible
    return dm_pair_visible(source, target, [f"human:{viewer_email}"] if viewer_email else [])


def _load_hidden_channel_names(workspace_id: str, viewer) -> set:
    db = SessionLocal()
    try:
        from app.boundary.access import hidden_channel_names
        return set(hidden_channel_names(db, workspace_id, viewer))
    finally:
        db.close()


class _StreamVisibility:
    """A person's stream filter: hidden thread names are loaded at connect
    and refreshed every REFRESH_SECONDS or when a `network.channel.*` event
    passes (thread created / access changed), so the per-event check needs
    no database round trip."""

    REFRESH_SECONDS = 30.0

    def __init__(self, workspace_id: str, viewer, hidden):
        self.workspace_id = workspace_id
        self.viewer = viewer
        self.email = viewer.email
        self.hidden = set(hidden)
        self._loaded_at = asyncio.get_event_loop().time()

    async def maybe_refresh(self, event: dict) -> None:
        now = asyncio.get_event_loop().time()
        etype = str(event.get("type") or "")
        if not (etype.startswith("network.channel.") or now - self._loaded_at >= self.REFRESH_SECONDS):
            return
        try:
            self.hidden = await asyncio.to_thread(_load_hidden_channel_names, self.workspace_id, self.viewer)
        except Exception as e:  # keep the previous set; never kill the stream
            logger.warning("stream: hidden-thread refresh failed: %s", e)
        self._loaded_at = now

    def allows(self, event: dict) -> bool:
        return _event_visible_to(event, self.email, self.hidden)


# ---------------------------------------------------------------------------
# GET /v1/events/agent-stream — wake-ups for agent connectors
# ---------------------------------------------------------------------------

AGENT_STREAM_KEEPALIVE_SECONDS = 15.0
# Streams end after a few minutes (with jitter) and the connector reconnects
# at once. That bounds how long a draining server keeps connections during a
# deploy and re-checks credentials and the rollout allowlist regularly.
AGENT_STREAM_MAX_SECONDS = 300.0
AGENT_STREAM_JITTER_SECONDS = 60.0


def _authorize_agent_stream(network, token, authorization):
    """Same credential check as GET /v1/events (workspace, device or bearer)."""
    db = SessionLocal()
    try:
        workspace_id, error, _legacy, _workspace = _resolve_and_auth_cached(db, network, token, authorization)
        return workspace_id, error
    finally:
        db.close()


@router.get("/events/agent-stream")
async def agent_event_stream(
    request: Request,
    network: str = Query(...),
    agent: Optional[str] = Query(None, description="Agent name; defaults to the X-Agent-Name header"),
    token: Optional[str] = Query(None),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Tell a connector when to poll, instead of it polling on a timer.

    Emits ``event: wake`` with ``{"kinds": [...]}`` (``message`` and/or
    ``control``) after a commit that may have something for this agent, plus a
    keepalive comment every 15 s. No event content is sent: the connector runs
    its normal ``GET /v1/events`` polls, which apply all access rules. Answers
    404 (``agent_stream_disabled``) unless the workspace is in
    ``AGENT_STREAM_WORKSPACES``; connectors then keep polling.
    """
    import random

    from app.boundary.agent_stream import may_stream
    from app.services import agent_stream
    from app.services.access_model import get_request_agent_name

    agent_name = (agent or get_request_agent_name() or "").strip()
    if not agent_name:
        return json_response(ResponseCode.BAD_REQUEST, "Missing agent name (X-Agent-Name header or agent query parameter)")
    workspace_id, error = await run_in_threadpool(
        _authorize_agent_stream, network, x_workspace_token or token, authorization,
    )
    if error is not None:
        return error
    if not await run_in_threadpool(may_stream, workspace_id):
        return json_response(
            ResponseCode.NOT_FOUND, "Agent stream is not enabled for this workspace",
            data={"reason": "agent_stream_disabled"},
        )

    address = agent_name if agent_name.startswith("openagents:") else f"openagents:{agent_name}"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + AGENT_STREAM_MAX_SECONDS + random.uniform(0, AGENT_STREAM_JITTER_SECONDS)

    async def wakes():
        sub = agent_stream.hub.subscribe(workspace_id, address)
        try:
            # Flush headers at once; proxies may otherwise hold the response.
            yield ": connected\n\n"
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0 or await request.is_disconnected():
                    break
                kinds = await sub.wait(min(AGENT_STREAM_KEEPALIVE_SECONDS, remaining))
                if kinds:
                    payload = _json.dumps({"kinds": sorted(kinds)}, separators=(",", ":"))
                    yield f"event: wake\ndata: {payload}\n\n"
                else:
                    yield ": keepalive\n\n"
            yield "event: reconnect\ndata: {}\n\n"
        finally:
            agent_stream.hub.unsubscribe(sub)

    return StreamingResponse(
        wakes(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# GET /v1/events/live — one workspace-level stream per browser tab
# ---------------------------------------------------------------------------

LIVE_STREAM_KEEPALIVE_SECONDS = 15.0
LIVE_STREAM_MAX_SECONDS = 300.0
LIVE_STREAM_JITTER_SECONDS = 60.0


@router.get("/events/live")
async def live_event_stream(
    request: Request,
    network: str = Query(...),
    token: Optional[str] = Query(None),
    access_token: Optional[str] = Query(None, description="Bearer token for browsers (EventSource cannot set headers)"),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Everything a web-app tab needs live, on one connection (beta).

    Enabled per workspace (setting ``realtime_stream``, or the
    ``AGENT_STREAM_WORKSPACES`` allowlist); otherwise 404 and the web app keeps
    its per-thread stream and timed panel refreshes. Sends:

    * unnamed SSE events: every workspace event this viewer may see, with the
      same visibility rules as ``/v1/events/stream`` (all threads; the tab
      picks what it shows);
    * ``event: wake`` ``{"topics": [...]}``: content-free "refetch this panel"
      hints (``discover``, ``todos``, ``knowledge``, ``files``, ...);
    * ``event: resync``: something may have been missed; poll to catch up;
    * ``event: reconnect`` after 5-6 minutes, and a keepalive every 15 s.
    """
    import random

    from app.services import agent_stream

    effective_token = x_workspace_token or token
    if not authorization and access_token:
        authorization = f"Bearer {access_token}"
    scope, error = await run_in_threadpool(
        _authorize_event_stream, network, effective_token, authorization, None,
    )
    if error is not None:
        return error
    workspace_id, viewer, dm_scope, hidden = scope
    if not agent_stream.live_stream_enabled():
        return json_response(
            ResponseCode.NOT_FOUND, "Live stream is not enabled on this server",
            data={"reason": "live_stream_disabled"},
        )
    stream_filter = _StreamVisibility(workspace_id, viewer, hidden) if dm_scope else None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LIVE_STREAM_MAX_SECONDS + random.uniform(0, LIVE_STREAM_JITTER_SECONDS)

    async def frames():
        sub = agent_stream.hub.subscribe_live(workspace_id)
        try:
            yield ": connected\n\n"
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0 or await request.is_disconnected():
                    break
                events, topics, resync = await sub.wait(min(LIVE_STREAM_KEEPALIVE_SECONDS, remaining))
                if not (events or topics or resync):
                    yield ": keepalive\n\n"
                    continue
                if resync:
                    yield "event: resync\ndata: {}\n\n"
                for data in events:
                    try:
                        event = _json.loads(data)
                        if stream_filter is not None:
                            await stream_filter.maybe_refresh(event)
                        if not read_state_stream_allows(event, viewer):
                            continue
                        if stream_filter is not None and not stream_filter.allows(event):
                            continue
                        yield f"id: {event.get('id', '')}\ndata: {data.decode()}\n\n"
                    except Exception:
                        continue
                if topics:
                    payload = _json.dumps({"topics": sorted(topics)}, separators=(",", ":"))
                    yield f"event: wake\ndata: {payload}\n\n"
            yield "event: reconnect\ndata: {}\n\n"
        finally:
            agent_stream.hub.unsubscribe(sub)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# GET /v1/events/stream — Server-Sent Events
# ---------------------------------------------------------------------------

def _authorize_event_stream(network, effective_token, authorization, channel=None):
    """Keep pool checkout, auth queries, and cleanup off the event loop."""
    db = SessionLocal()
    try:
        workspace = db.execute(
            select(Workspace).where(_workspace_filter(network))
        ).scalar_one_or_none()
        if not workspace:
            return None, json_response(ResponseCode.NOT_FOUND, "Network not found")
        if not _verify_workspace_access(workspace, effective_token, authorization):
            return None, json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
        workspace_id = str(workspace.id)
        from app.boundary.access import hidden_channel_names, resolve_viewer
        viewer = resolve_viewer(db, workspace, effective_token, authorization)
        dm_scope = _dm_viewer_scope(viewer) if getattr(viewer, "kind", None) == "human" else None
        hidden = set(hidden_channel_names(db, workspace_id, viewer)) if dm_scope else set()
        if dm_scope and channel and channel in hidden:
            return None, json_response(ResponseCode.FORBIDDEN, "No access to this thread")
        return (workspace_id, viewer, dm_scope, hidden), None
    finally:
        db.close()


@router.get("/events/stream")
async def stream_events(
    request: Request,
    network: str = Query(...),
    channel: Optional[str] = Query(None),
    token: Optional[str] = Query(None),
    access_token: Optional[str] = Query(None, description="Bearer token for browsers (EventSource cannot set headers); identifies the signed-in person"),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Stream new events via Server-Sent Events (SSE).

    Uses Redis pub/sub under the hood. Falls back gracefully — if Redis
    is unavailable the connection closes and the client should fall back
    to polling.

    Visibility matches polling: the viewer is resolved once at connect (a
    bearer — header or `access_token` — wins over the workspace token). For a
    person, private threads they cannot see and DMs they are not a side of are
    never streamed. Machines / identified agents receive everything.
    """
    effective_token = x_workspace_token or token
    if not authorization and access_token:
        authorization = f"Bearer {access_token}"

    scope, error = await run_in_threadpool(
        _authorize_event_stream, network, effective_token, authorization, channel,
    )
    if error is not None:
        return error
    workspace_id, viewer, dm_scope, hidden = scope
    target_prefix = f"channel/{channel}" if channel else None
    stream_filter = _StreamVisibility(workspace_id, viewer, hidden) if dm_scope else None

    async def event_generator():
        # Flush headers immediately, even when the workspace is quiet. Without
        # a first chunk, compression/proxies can hold the response until the
        # 30s keepalive; worker recycling before then turns an idle SSE into 500.
        yield ": connected\n\n"
        keepalive_interval = 30
        last_keepalive = asyncio.get_event_loop().time()

        # subscribe_events yields raw event bytes, plus None on idle ticks
        # (~1/s). The idle tick is what lets us emit keepalives and notice a
        # disconnected client during long quiet periods — previously both were
        # gated behind an actual event arriving, so a silent stream sent zero
        # bytes and proxies dropped the connection, leaving clients stuck on
        # "thinking…".
        async for data in cache.subscribe_events(f"ws:{workspace_id}:events"):
            if await request.is_disconnected():
                break

            if data is not None:
                try:
                    event = _json.loads(data)
                    if stream_filter is not None:
                        await stream_filter.maybe_refresh(event)
                    if not read_state_stream_allows(event, viewer):
                        pass
                    elif stream_filter is not None and not stream_filter.allows(event):
                        pass
                    elif not (target_prefix and event.get("target", "") != target_prefix):
                        event_id = event.get("id", "")
                        yield f"id: {event_id}\ndata: {data.decode()}\n\n"
                        last_keepalive = asyncio.get_event_loop().time()
                except Exception:
                    pass

            now = asyncio.get_event_loop().time()
            if now - last_keepalive >= keepalive_interval:
                yield ": keepalive\n\n"
                last_keepalive = now

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
