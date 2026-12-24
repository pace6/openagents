"""Persist a completed handoff and its wake in the same transaction."""

from dataclasses import replace
from functools import partial
from uuid import uuid4

from sqlalchemy import select

from app.business.room_completion import (
    CompletionAccess, CompletionHandoff, CompletionQuestion, CompletionUpdate, ReprepareCompletion,
)
from app.config import config
from app.infrastructure.postgres.conversations import _message, _scope_state
from app.infrastructure.postgres.stop_history import PostgresStopHistory
from app.models import Channel, Workspace
from app.services import room_completion
from app.services.event_delivery import event_payload, publish_event_snapshot
from app.services.event_store import ExactTarget, MessageIds, RowConsistency
from app.services.thread_collaboration import instruction_blocks


def _stored_reply(answer, consistency=RowConsistency.REFRESH):
    store = _scope_state.get().store
    reply = store.get_events(
        MessageIds((answer.id,), ExactTarget(answer.target)), consistency,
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

    async def apply(self, answer, decision, plan):
        db = _scope_state.get().store.db
        # Locked, or a deletion between this read and the write below would be undone.
        saved = _stored_reply(answer, RowConsistency.FOR_UPDATE_REFRESH)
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
        handoff = None
        if targets:
            instructions = instruction_blocks(db, workspace.id, channel.name, targets) if config.THREAD_COLLABORATION_ENABLED else {}
            handoff = CompletionHandoff(assignment_id, channel.id, targets[0], instructions)
        update = plan(message, handoff)
        assignment = self.messages.append(update.assignment).message if update.assignment is not None else None
        reply.metadata_ = update.reply.metadata
        return CompletionUpdate(_message(reply), assignment)

    def publish_effect(self, update):
        return partial(_publish, update)


def _publish(update):
    workspace_id = update.reply.network_id
    publish_event_snapshot(workspace_id, event_payload(update.reply))
    if update.assignment is not None:
        publish_event_snapshot(workspace_id, event_payload(update.assignment), invalidate=False)
