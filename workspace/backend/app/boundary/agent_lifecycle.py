"""Authorize agent lifecycle events and preserve their entry-specific receipts."""

import asyncio

from fastapi import HTTPException
from openagents.core.onm_mods import EventRejected
from app.event_context import EventContext

from app.boundary.event_access import authorize_event
from app.business.agent_lifecycle import (
    AgentLifecycleEvent, AgentLifecycleKind, AgentLifecyclePort, AgentLifecycleRejected,
)


_lifecycle: AgentLifecyclePort


def bind_agent_lifecycle(operations: AgentLifecyclePort, open_scope):
    global _lifecycle, _open_scope
    _lifecycle = operations
    _open_scope = open_scope


async def post_agent_lifecycle(event, context, *, rollback_revoked=False):
    if authorize_event(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    change = AgentLifecycleEvent(
        event.id, event.network, AgentLifecycleKind(event.type), event.source, event.target,
        event.timestamp, event.payload, event.metadata, getattr(event.visibility, "value", event.visibility),
    )
    db = context.extra["db"]
    with _open_scope(db, change.network_id):
        try:
            if change.type == AgentLifecycleKind.JOIN:
                return _lifecycle.connect_agent(change, context.extra.get("token"), rollback_revoked=rollback_revoked)
            if change.type == AgentLifecycleKind.LEAVE:
                return _lifecycle.disconnect_agent(change, rollback_revoked=rollback_revoked)
            if change.type == AgentLifecycleKind.REMOVE:
                return _lifecycle.remove_agent(change, rollback_revoked=rollback_revoked)
            return _lifecycle.record_agent_presence(change, rollback_revoked=rollback_revoked)
        except AgentLifecycleRejected as exc:
            if exc.reason == "built_in_agent":
                raise HTTPException(status_code=403, detail=exc.detail) from exc
            if exc.reason in ("invalid_agent_name", "display_name_conflict"):
                event.metadata.update(reject_reason=exc.reason, reject_detail=exc.detail)
            if exc.reason == "session_revoked":
                raise
            raise EventRejected("workspace_mod", exc.reason) from exc


def emit_agent_lifecycle(event, workspace, db, *, token):
    context = EventContext(network_id=str(workspace.id), agent_address=event.source,
                              db=db, workspace=workspace, token=token)
    try:
        return asyncio.run(post_agent_lifecycle(event, context))
    except EventRejected:
        return None


def release_hosted_agent(db, workspace_id, agent):
    with _open_scope(db, workspace_id):
        _lifecycle.release_hosted_agent(agent)
