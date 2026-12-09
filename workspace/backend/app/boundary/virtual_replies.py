"""Authorize a connector’s answer before relaying it from an assistant room."""

import asyncio

from fastapi import HTTPException
from openagents.core.onm_events import Event

from app.boundary.event_access import authorize_event
from app.event_context import EventContext
from app.services import virtual_rooms as rooms
from app.services.virtual_replies import deliver


def post_from_connector(db, workspace, body, token, authorization, background_tasks):
    from app.services.agent_sessions import validate_session
    from app.response import success_response
    from app.services.access_model import agent_name_from_source
    from app.services.message_attachments import payload_without_credentials
    from app.services.message_delivery import prepare_delivery
    from app.boundary.post_audience import tell_about_posted
    from app.services.visibility import resolve_viewer

    name = agent_name_from_source(body.source)
    viewer = resolve_viewer(db, workspace, token, authorization, agent_name=name)
    if body.type != "workspace.message.posted" or not name or not viewer.is_agent or viewer.agent_name != name:
        raise HTTPException(403, "Reserved room name")
    event = Event(type=body.type, source=body.source, target=body.target,
                  payload=payload_without_credentials(body.payload), metadata=dict(body.metadata or {}),
                  visibility="channel", network=str(workspace.id))
    event.metadata.pop("_delivery_hash", None)
    bearer = authorization.split(" ", 1)[1] if authorization and authorization.lower().startswith("bearer ") else None
    context = EventContext(network_id=str(workspace.id), agent_address=body.source, db=db, workspace=workspace,
                              token=token, bearer_token=bearer)
    if authorize_event(event, context) is None:
        raise HTTPException(401, "Invalid workspace credentials")
    if validate_session(db, workspace.id, name, event.metadata.get("session_id")):
        raise HTTPException(401, "session_revoked: another client is now running as this agent")
    if body.idempotency_key:
        try:
            receipt = prepare_delivery(db, event, body.idempotency_key)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if receipt:
            return success_response(rooms.snapshot(receipt))
    receipt, dm = asyncio.run(deliver(db, workspace, event))
    if dm is not None:
        background_tasks.add_task(tell_about_posted, str(workspace.id), dm)
    return success_response(receipt)
