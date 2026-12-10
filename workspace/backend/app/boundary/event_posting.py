"""Apply the Workspace event entry checks and queue the response's effects.

The raw event entry: a presented person's bearer identity takes precedence over the Workspace credential
unless it repeats the machine token, and a person needs at least the member role. Without a separate person
identity, the shared Workspace credential or an unscoped connection credential of the same Workspace can
authorize the event. A live room-scoped credential alone authorizes only its own agent's join, heartbeat,
leave and posts in its own room; Boundary cleans such posts and scopes the reply, and refuses every other
use of that credential unless the ordinary access check already authorized the request. A deleted Workspace
is closed to every caller. Credential-free access is open when there is no shared Workspace credential and
sign-in is not required. The entry answers 401 when authorization fails, 403 when a person targets a room
they cannot see, 400 for a missing Workspace identifier or a non-message idempotency key, and 404 for an
unknown Workspace. It refuses the recall and collaboration event kinds with 403 (their feature entries
authorize and write them), and a reserved assistant-room target unless the call is an authorized agent
reply for that room.
"""

import asyncio
import logging
from typing import Optional
from uuid import UUID

from fastapi import BackgroundTasks
from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected
from pydantic import BaseModel

from app.boundary.agent_lifecycle import post_agent_lifecycle
from app.boundary.conversations import classify_task_post, post_room_event, route_room_completion
from app.boundary.event_tasks import schedule_deferred_routing, schedule_message_followups
from app.boundary.network_events import post_control_event, record_network_event
from app.boundary.room_lifecycle import check_room_create, post_room_lifecycle
from app.business.agent_lifecycle import AGENT_LIFECYCLE_EVENTS, AgentLifecycleKind, AgentLifecycleRejected
from app.business.direct_messages import SESSION_REVOKED, DeliveryConflict
from app.business.network_events import CONTROL_EVENT, CommandSessionRevoked
from app.business.room_lifecycle import RoomLifecycleRejected
from app.business.room_messages import AppendedRoomMessage, RoomMessageRejected
from app.business.room_post_rules import InvalidMessageTarget
from app.business.rooms import RAW_ROOM_LIFECYCLE_EVENTS
from app.event_context import EventContext
from app.response import ResponseCode, json_response, success_response
from app.services import link_previews
from app.services.event_delivery import event_payload, publish_event_snapshot


logger = logging.getLogger("app.routers.events")


class EventPostRefused(ValueError):
    def __init__(self, code: ResponseCode, message: str):
        super().__init__(message)
        self.code = code


class SendEventRequest(BaseModel):
    type: str
    source: str
    target: str
    payload: Optional[dict] = None
    metadata: Optional[dict] = None
    visibility: Optional[str] = "channel"
    network: Optional[str] = None   # workspace ID or slug
    idempotency_key: Optional[UUID] = None


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    """Extract bearer token from Authorization header."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None



def _attribute_direct_sender(db, workspace, token, authorization, source, payload):
    """Return (source, payload) for a direct message, rewritten to the
    signed-in person's own address when the caller is a person."""
    from app.services.access_model import agent_name_from_source
    from app.boundary.access import resolve_viewer
    try:
        viewer = resolve_viewer(db, workspace, token, authorization,
                                agent_name=agent_name_from_source(source))
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("events: could not resolve DM sender: %s", e)
        return source, payload
    if viewer.kind != "human" or not viewer.email:
        return source, payload
    payload = dict(payload or {})
    payload["sender_email"] = viewer.email
    payload["sender_id"] = viewer.email
    return f"human:{viewer.email}", payload


def prepare_event_post(body: SendEventRequest, db, workspace, x_workspace_token, authorization):
    # v1.1 visibility: a person may not post into a private thread they are
    # not a participant of (machines are exempt; event authorization still
    # runs its own checks after this).
    _viewer = None
    if body.target and str(body.target).startswith("channel/"):
        from app.services.access_model import agent_name_from_source
        from app.boundary.access import can_view_channel_name, resolve_viewer
        _viewer = resolve_viewer(db, workspace, x_workspace_token, authorization,
                                 agent_name=agent_name_from_source(body.source))
        if _viewer.is_human and not can_view_channel_name(
            db, str(workspace.id), _viewer, str(body.target)[len("channel/"):]
        ):
            raise EventPostRefused(ResponseCode.FORBIDDEN, "No access to this thread")

    # Direct messages are attributed to the real sender. The web client posts
    # people's DMs as `source="human:user"`, which made them unreachable for
    # the recipient (their conversation query looks for `human:<email>`) and
    # unattributable for privacy checks. A signed-in person is always stored
    # as themselves, whatever source the client sent; machine / agent callers
    # keep the source they declared (agents reply to `event.source`).
    source = body.source
    # An attachment's URL is stored without the sender's tokens (message_attachments.py).
    from app.services.message_attachments import payload_without_credentials
    payload = payload_without_credentials(body.payload)
    if (body.visibility or "") == "direct" or body.type in ("network.channel.create", "workspace.message.posted"):
        source, payload = _attribute_direct_sender(db, workspace, x_workspace_token, authorization,
                                                   source, payload)
        if body.type == "network.channel.create":
            from app.boundary.access import resolve_viewer
            creator = resolve_viewer(db, workspace, x_workspace_token, authorization)
            if creator.kind == "human" and creator.email:
                try:
                    payload = check_room_create(db, str(workspace.id), creator, payload or {})
                except RoomLifecycleRejected as exc:
                    raise EventPostRefused(ResponseCode.FORBIDDEN, str(exc)) from exc

    # Who Yumi acts for is the server's to say: drop any client copy, then
    # record the signed-in sender of a message.
    from app.services.personal_assistant import ACTING_FOR
    server_metadata = (ACTING_FOR, link_previews.PENDING, link_previews.PREVIEW)
    metadata = {k: v for k, v in (body.metadata or {}).items() if k not in server_metadata}
    preview_url = None
    if body.type == "workspace.message.posted":
        from app.boundary.access import resolve_viewer
        sender = _viewer or resolve_viewer(db, workspace, x_workspace_token, authorization)
        if sender.kind == "human" and sender.email:
            metadata[ACTING_FOR] = sender.email
        if str(body.target or "").startswith("channel/") and (payload or {}).get("message_type", "chat") == "chat":
            preview_url = link_previews.first_link((payload or {}).get("content"))
            if preview_url:
                metadata[link_previews.PENDING] = True

    # Build ONM Event
    event = Event(
        type=body.type,
        source=source,
        target=body.target,
        payload=payload,
        metadata=metadata,
        visibility=body.visibility or "channel",
        network=str(workspace.id),
    )

    # Keep event authorization and the operation on the request session.
    context = EventContext(
        network_id=str(workspace.id),
        agent_address=source,
        db=db,
        workspace=workspace,
        token=x_workspace_token,
        bearer_token=_extract_bearer(authorization),
        # A person's message answers before the routing model is asked
        # (the deferred routing operation is queued below after the commit).
        defer_routing=body.type == "workspace.message.posted" and str(source).startswith("human:"),
    )
    return event, context, preview_url


def post_http_room_message(event, context, background_tasks, key, preview_url):
    item = event.metadata.get("in_reply_to")
    correlated = (event.target.startswith("channel/") and event.source.startswith("openagents:") and isinstance(item, str)
                  and event.metadata.get("status_kind") == "completed")
    try:
        result = asyncio.run(post_room_event(
            event, context, key=key, item=item if correlated else None, schedule=background_tasks.add_task,
        ))
    except DeliveryConflict as exc:
        return json_response(ResponseCode.CONFLICT, str(exc))
    except InvalidMessageTarget as exc:
        return json_response(ResponseCode.UNPROCESSABLE_ENTITY, str(exc))
    except RoomMessageRejected as exc:
        return json_response(ResponseCode.UNAUTHORIZED, str(exc))
    except EventRejected as exc:
        reason = exc.reason or "rejected"
        if key and reason == "rejected by guard":
            reason = "Invalid workspace credentials"
        code = ResponseCode.FORBIDDEN if "forbidden" in reason or "locked" in reason else ResponseCode.UNAUTHORIZED
        return json_response(code, reason)

    snapshot = event_payload(result.message)
    if isinstance(result, AppendedRoomMessage):
        from app.routers.erawan_builder import forward_progress

        workspace_id = result.message.network_id
        schedule_deferred_routing(background_tasks, workspace_id, snapshot)
        if result.classify_task and result.message.source.startswith("openagents:"):
            background_tasks.add_task(classify_task_post, result.message)
        schedule_message_followups(background_tasks, workspace_id, snapshot, builder_progress=forward_progress)
        if result.route_completion:
            background_tasks.add_task(route_room_completion, result.message)
        if preview_url:
            other_tasks = BackgroundTasks(tuple(background_tasks.tasks))
            background_tasks.tasks.clear()
            background_tasks.add_task(link_previews.alongside, other_tasks, workspace_id, result.message.id, preview_url)
    response = {key: value for key, value in snapshot.items() if key != "visibility"}
    return scrub_if_guest_agent(
        context.extra["db"], context.extra["workspace"], result.message.source, success_response(response),
    )


def post_non_message_event(event, context, background_tasks, *, publish=publish_event_snapshot):
    """The raw entry of a command, an agent lifecycle event, a room lifecycle event, a presence or an
    open-ended event. A revoked session answers 401. After a successful no-op ping it commits any identity
    refresh the sign-in check staged; after any successful write it publishes the event before returning
    the receipt, which leaves out the visibility that the poll shows.
    """
    db, workspace = context.extra["db"], context.extra["workspace"]
    control = event.type == CONTROL_EVENT
    lifecycle = event.type in AGENT_LIFECYCLE_EVENTS
    room_lifecycle = event.type in RAW_ROOM_LIFECYCLE_EVENTS
    try:
        if control:
            result = asyncio.run(post_control_event(event, context))
        elif lifecycle:
            result = asyncio.run(post_agent_lifecycle(event, context, rollback_revoked=True))
        elif room_lifecycle:
            result = asyncio.run(post_room_lifecycle(event, context))
        else:
            result = record_network_event(event, context)
    except (CommandSessionRevoked, AgentLifecycleRejected, RoomLifecycleRejected):
        return json_response(ResponseCode.UNAUTHORIZED, SESSION_REVOKED)
    except EventRejected as exc:
        # Surface the reason so clients can roll back optimistic UI on
        # specific failures (e.g. routine_channel_locked,
        # channel_join_forbidden). 403 distinguishes "you can't do this"
        # from generic auth failures.
        reason = exc.reason or "rejected"
        code = ResponseCode.FORBIDDEN if "forbidden" in reason or "locked" in reason \
            else ResponseCode.UNAUTHORIZED
        return json_response(code, reason)

    if lifecycle and event.type == AgentLifecycleKind.PING and db.in_transaction():
        # Save the caller's user record if viewer resolution created or
        # refreshed it and the successful ping had no presence to save.
        db.commit()
    workspace_id = str(workspace.id)
    event_snapshot = {
        "id": result.id,
        "type": result.type,
        "source": result.source,
        "target": result.target,
        "payload": result.payload,
        "metadata": result.metadata,
        "timestamp": result.timestamp,
        "visibility": getattr(getattr(result, "visibility", None), "value", None)
        or str(getattr(result, "visibility", None) or event.visibility or "channel"),
    }
    schedule_deferred_routing(background_tasks, workspace_id, event_snapshot)
    publish(workspace_id, event_snapshot)

    return scrub_if_guest_agent(db, workspace, result.source, success_response({
        "id": result.id,
        "type": result.type,
        "source": result.source,
        "target": result.target,
        "payload": result.payload,
        "timestamp": result.timestamp,
        "metadata": result.metadata,
    }))


def scrub_if_guest_agent(db, workspace, source, response):
    """A guest's agent in a jam never gets people's addresses back from its own post."""
    if not str(source or "").startswith("openagents:"):
        return response
    from app.models import WorkspaceMember
    from app.services.room_agents import is_guest_agent, scrub_for_scoped
    if not is_guest_agent(db.get(WorkspaceMember, (str(workspace.id), str(source)[len("openagents:"):]))):
        return response
    return scrub_for_scoped(response, None)
