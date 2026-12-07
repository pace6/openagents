"""Read a pending route, then persist the decision and its hidden copy."""

import logging
from copy import deepcopy
from dataclasses import replace
from functools import partial

from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected
from app.event_context import EventContext
from sqlalchemy import select

from app.access import verify_workspace_access
from app.business.approvals import HeldApprovalStaging
from app.business.conversations import Message
from app.business.deferred_routing import DeferredDecision, DeferredRouting, DeferredUpdate
from app.business.room_routing import routing_choice
from app.business.notifications import NotificationStaging
from app.infrastructure.postgres.conversations import _message, _scope_state
from app.models import Channel, Workspace
from app.services import room_routing
from app.services.event_delivery import event_payload, publish_event_snapshot
from app.services.event_store import MessageIds, RowConsistency
from app.services.thread_collaboration import apply_instructions


logger = logging.getLogger(__name__)
PENDING = "routing_deferred"


class PostgresDeferredRouting:
    def __init__(self, work, messages, approvals: HeldApprovalStaging, notifications: NotificationStaging):
        self.work = work
        self.messages = messages
        self.approvals = approvals
        self.notifications = notifications

    def pending(self, message_id):
        store = _scope_state.get().store
        record = store.get_events(MessageIds((message_id,))).get(message_id)
        pending = ((record.metadata_ or {}) if record else {}).get(PENDING)
        if not isinstance(pending, dict):
            return None
        channel_id = store.db.scalar(select(Channel.id).where(
            Channel.workspace_id == store.workspace_id, Channel.name == record.target.removeprefix("channel/"),
            Channel.status == "active",
        ))
        candidates = tuple(str(name) for name in pending.get("candidates") or [])
        return DeferredRouting(_message(record), candidates, channel_id)

    async def choose(self, request):
        store = _scope_state.get().store
        db = store.db
        channel = db.get(Channel, request.room_id)
        workspace = db.get(Workspace, store.workspace_id)
        message = request.message
        metadata = dict(message.metadata)
        metadata.pop(PENDING, None)
        event = replace(message, payload=deepcopy(message.payload or {}), metadata=metadata)
        candidates = list(request.candidates)
        targets = tuple(name for name in await room_routing.route_with_llm(
            channel, event, db, workspace, allow_human_stop=True, allowed_agents=candidates,
        ) if name in candidates)
        if not targets and metadata.get("routing_decision") != "stop":
            routing_choice(event, candidates)
            metadata["routing_decision"] = "ask"
        return DeferredDecision(targets, metadata)

    def end_read(self):
        _scope_state.get().store.db.rollback()

    async def save(self, request, decision, after_commit):
        store = _scope_state.get().store
        message_id = request.message.id
        record = store.get_events(MessageIds((message_id,)), RowConsistency.FOR_UPDATE).get(message_id)
        metadata = dict((record.metadata_ or {}) if record else {})
        if not isinstance(metadata.pop(PENDING, None), dict):
            self.work.release_read_locks()
            return None
        self.work.write()
        record.metadata_ = metadata
        if decision is None or metadata.get("recalled"):
            return None
        record.metadata_ = {**metadata, **{
            key: decision.metadata[key] for key in ("routing_decision", "router_unavailable", "routing_choice")
            if key in decision.metadata
        }}
        assignment = await self._assignment(store, record, request.room_id, decision.targets, after_commit) if decision.targets else None
        logger.info("deferred_routing: %s -> %s", message_id, decision.targets or record.metadata_.get("routing_decision"))
        return DeferredUpdate(_message(record), assignment)

    async def _assignment(self, store, record, channel_id, targets, after_commit):
        from app.services.service_requests import gate_requests

        db = store.db
        workspace = db.get(Workspace, store.workspace_id)
        if not verify_workspace_access(workspace, workspace.password_hash, None, db=db, min_role="member"):
            logger.warning("deferred_routing: %s not delivered: rejected by guard", record.id)
            return None
        event = Event(
            type=record.type, source=record.source, target=record.target, visibility=record.visibility or "channel",
            payload={**deepcopy(record.payload or {}), "message_type": "chat"},
            metadata={"routing_assignment": {
                "message_id": record.id, "agent": targets[0], "agents": list(targets), "thread_id": channel_id,
                "automatic": True,
            }, "acting_for": record.source.removeprefix("human:").lower(), "target_agents": list(targets)},
        )
        context = EventContext(network_id=store.workspace_id, agent_address=event.source, db=db,
                                  workspace=workspace, token=workspace.password_hash)

        def append(card):
            return self.messages.append(Message(card.id, store.workspace_id, card.type, card.source, card.target,
                                                card.timestamp, card.payload, card.metadata, card.visibility))

        async def stage_card(card):
            append(card)

        try:
            await gate_requests(event, context, stage_card=stage_card, approvals=self.approvals,
                                notifications=self.notifications, after_commit=after_commit)
        except EventRejected as exc:
            logger.warning("deferred_routing: %s not delivered: %s", record.id, exc.reason)
            return None
        apply_instructions(event, context)
        return append(event)

    def publish_effect(self, update):
        return partial(_publish, update)


def _publish(update):
    workspace_id = update.message.network_id
    publish_event_snapshot(workspace_id, event_payload(update.message))
    if update.assignment:
        snapshot = event_payload(update.assignment.message)
        publish_event_snapshot(workspace_id, snapshot, update.assignment.notices, invalidate=False)
