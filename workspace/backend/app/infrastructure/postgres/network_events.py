"""Persist commands and reuse the existing general event poll queries."""

import json
import logging
import time
from dataclasses import replace
from typing import TypeVar
from uuid import uuid4

from sqlalchemy import update

from app import cache
from app.business.agent_lifecycle import AgentLifecycleEvent
from app.business.rooms import RoomLifecycleEvent
from app.business.network_events import AgentCommand, NetworkEvent, NetworkEventPage, PersonPresence
from app.business.owned_changes import BrowserChange, EntryChange, FileChange
from app.infrastructure.postgres.conversations import (
    PostgresUnitOfWork, _scope_state, open_read_scope, schedule_effects,
)
from app.models import Channel as ChannelRecord, EventRecord
from app.services.event_store import (
    PollMatch, PollScope, PollWindow,
)


logger = logging.getLogger(__name__)
EventToAppend = TypeVar(
    "EventToAppend", AgentCommand, AgentLifecycleEvent, RoomLifecycleEvent, FileChange, EntryChange, BrowserChange,
    NetworkEvent, PersonPresence,
)


class PostgresNetworkEvents:
    def append(self, event: NetworkEvent, *, room_activity: str | None = None) -> NetworkEvent:
        saved = _append_event(event)
        if room_activity is not None:
            store = _scope_state.get().store
            store.db.execute(update(ChannelRecord).where(
                ChannelRecord.workspace_id == store.workspace_id,
                ChannelRecord.name == room_activity,
            ).values(last_event_at=saved.timestamp))
            store.db.flush()
        return saved

    def page(self, query):
        store = _scope_state.get().store
        result = store.read_events(
            PollScope(query.target, query.channel, query.conversation, query.member),
            PollWindow(query.after, query.before, query.sort, query.limit),
            PollMatch(query.event_type, query.search, query.exclude_message_types,
                      None, query.hidden_targets, query.dm_addresses),
        )
        rows = [NetworkEvent(row.id, row.network_id, row.type, row.source, row.target,
                             row.timestamp, row.payload, row.metadata_, row.visibility)
                for row in result.rows]
        return NetworkEventPage(rows, result.after_position, result.head_snapshot, result.empty_membership,
                                result.invalid_conversation, result.scanned_cursor, result.scanned_more)


def _append_event(event: EventToAppend) -> EventToAppend:
    store = _scope_state.get().store
    saved = replace(event, timestamp=max(event.timestamp or 0, int(time.time() * 1000)))
    store.db.add(EventRecord(
        id=saved.id, network_id=store.workspace_id, type=saved.type,
        source=saved.source, target=saved.target, timestamp=saved.timestamp,
        payload=saved.payload, metadata_=saved.metadata, visibility=saved.visibility,
    ))
    store.db.flush()
    return saved


class PostgresPresence:
    def append(self, event: PersonPresence) -> PersonPresence:
        return _append_event(event)


class PostgresAgentCommands:
    def __init__(self, work: PostgresUnitOfWork, *, publish=False):
        self.work = work
        self.publish = publish

    def append(self, command):
        saved = _append_event(command)
        self.work.write()
        if self.publish:
            self.work.after_caller_commit(_command_snapshot_effect(saved))
        return saved


def _command_snapshot_effect(saved: AgentCommand):
    # The system command snapshot does not include visibility.
    data = json.dumps({
        "id": saved.id, "type": saved.type, "source": saved.source, "target": saved.target,
        "payload": saved.payload, "metadata": saved.metadata, "timestamp": saved.timestamp,
    }, default=str, separators=(",", ":")).encode()
    topic = f"ws:{saved.network_id}:events"

    def publish():
        try:
            cache.publish_event(topic, data)
        except Exception:
            logger.warning("Could not publish agent command", exc_info=True)

    return publish


def stage_agent_command(db, workspace, agent, action, payload):
    """Append a system command and let the legacy parent's session commit it."""
    workspace_id = str(workspace.id)
    command = AgentCommand(
        str(uuid4()), workspace_id, "human:system", f"openagents:{agent}", 0,
        {"action": action, **(payload or {})}, {}, "direct",
    )
    with open_read_scope(db, workspace_id):
        work = PostgresUnitOfWork(schedule_effects)
        PostgresAgentCommands(work, publish=True).append(command)
