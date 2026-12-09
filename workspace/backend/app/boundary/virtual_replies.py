"""Authorize and translate connector and runtime answers to assistant notes."""

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager

from fastapi import HTTPException
from openagents.core.onm_events import Event

from app.boundary.event_access import authorize_event
from app.boundary import post_audience
from app.business.assistant_answers import AnswerId, AssistantAnswerPort, ConnectorReply, HostedReply
from app.business.assistant_notes import AssistantNoteRefused
from app.business.conversations import AppendedMessage, Message
from app.business.message_delivery import DeliveryConflict
from app.event_context import EventContext
from app.response import success_response
from app.services.access_model import agent_name_from_source
from app.services.event_delivery import event_payload
from app.services.message_attachments import payload_without_credentials
from app.services.virtual_rooms import publish_snapshot
from app.services.visibility import resolve_viewer


_binding: tuple[AssistantAnswerPort, Callable[..., AbstractContextManager]]


def bind_assistant_answers(operations: AssistantAnswerPort, open_scope):
    global _binding
    _binding = operations, open_scope


def _message(event, workspace_id):
    return Message(event.id, str(workspace_id), event.type, event.source, event.target, event.timestamp,
                   event.payload, event.metadata, event.visibility)


async def _answer(db, workspace, agent, reply, key=None):
    operations, open_scope = _binding
    with open_scope(db, workspace.id):
        try:
            result = await operations.answer(agent, reply.message.target.removeprefix("channel/"), reply, key)
        except AssistantNoteRefused as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except DeliveryConflict as exc:
            raise HTTPException(409, str(exc)) from exc
    if isinstance(result, AnswerId):
        return {"id": result.id}, None
    snapshot = event_payload(result.message)
    if isinstance(result, AppendedMessage):
        publish_snapshot(str(workspace.id), snapshot)
        return snapshot, snapshot
    return snapshot, None


def post_from_connector(db, workspace, body, token, authorization, background_tasks):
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
    reply = ConnectorReply(_message(event, workspace.id))
    receipt, dm = asyncio.run(_answer(db, workspace, name, reply, body.idempotency_key))
    if dm is not None:
        background_tasks.add_task(post_audience.tell_about_posted, str(workspace.id), dm)
    return success_response(receipt)


async def post_from_runtime(db, workspace, event, *, only_if_unanswered):
    agent = event.source.removeprefix("openagents:")
    reply = HostedReply(_message(event, workspace.id), only_if_unanswered)
    _, dm = await _answer(db, workspace, agent, reply)
    return dm
