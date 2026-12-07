"""Persist a completed handoff and its wake in the same transaction."""

from dataclasses import replace
from functools import partial
from uuid import uuid4

from sqlalchemy import select

from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE
from app.business.room_completion import CompletionAccess, CompletionQuestion, CompletionUpdate, ReprepareCompletion
from app.config import config
from app.infrastructure.postgres.conversations import _message, _scope_state
from app.infrastructure.postgres.stop_history import PostgresStopHistory
from app.models import Channel, Workspace
from app.services import room_completion
from app.services.event_delivery import event_payload, publish_event_snapshot
from app.services.event_store import ExactTarget, MessageIds, RowConsistency
from app.services.thread_collaboration import instruction_blocks


def _stored_reply(answer):
    store = _scope_state.get().store
    reply = store.get_events(
        MessageIds((answer.id,), ExactTarget(answer.target)), RowConsistency.REFRESH,
    ).get(answer.id)
    if reply is None:
        return None
    db = store.db
    workspace = db.get(Workspace, store.workspace_id)
    channel = db.scalar(select(Channel).where(
        Channel.workspace_id == store.workspace_id, Channel.name == answer.target.removeprefix("channel/"),
    ))
    if workspace is None or channel is None:
        return None
    return reply, workspace, channel


class PostgresRoomCompletion:
    def __init__(self, messages, access: CompletionAccess):
        self.messages = messages
        self.access = access

    async def question(self, answer):
        db = _scope_state.get().store.db
        try:
            saved = _stored_reply(answer)
            if saved is None:
                return None
            reply, workspace, channel = saved
            message = replace(_message(reply), metadata=dict(reply.metadata_ or {}))
            question = await room_completion.completion_targets(
                db, workspace, channel, message, access=self.access, history=PostgresStopHistory(), prepare=True, committed=True,
            )
            return question if isinstance(question, CompletionQuestion) else None
        finally:
            db.rollback()

    async def apply(self, answer, decision):
        db = _scope_state.get().store.db
        saved = _stored_reply(answer)
        if saved is None:
            return None
        reply, workspace, channel = saved
        message = replace(_message(reply), metadata=dict(reply.metadata_ or {}))
        assignment_id = str(uuid4())
        targets = await room_completion.completion_targets(
            db, workspace, channel, message, access=self.access, history=PostgresStopHistory(), committed=True,
            assignment_id=assignment_id, decision_before_lock=decision,
        )
        if isinstance(targets, ReprepareCompletion):
            return targets
        if message.metadata == (reply.metadata_ or {}):
            return None
        assignment = None
        if targets:
            handoff = message.metadata["orchestration"]
            agent = targets[0]
            instructions = instruction_blocks(db, workspace.id, channel.name, targets) if config.THREAD_COLLABORATION_ENABLED else {}
            instructions[agent] = (instructions.get(agent, "") + "\nNext task for this request: " + handoff["task"]).strip()
            assignment = self.messages.append(Message(
                assignment_id, message.network_id, message.type, message.source, message.target,
                message.timestamp + 1, message.payload,
                {
                    "routing_assignment": {"message_id": message.id, "agent": agent, "agents": targets,
                                           "thread_id": channel.id, "automatic": True},
                    "target_agents": targets,
                    "orchestration": handoff,
                    "requester_email": message.metadata.get("requester_email"),
                    "cloud_agent_depth": message.metadata.get("cloud_agent_depth", 0),
                    "thread_agent_instructions": instructions,
                },
                message.visibility,
            )).message
            message.metadata["target_agents"] = [NO_RESPONSE]
        reply.metadata_ = message.metadata
        return CompletionUpdate(_message(reply), assignment)

    def publish_effect(self, update):
        return partial(_publish, update)


def _publish(update):
    workspace_id = update.reply.network_id
    publish_event_snapshot(workspace_id, event_payload(update.reply))
    if update.assignment is not None:
        publish_event_snapshot(workspace_id, event_payload(update.assignment), invalidate=False)
