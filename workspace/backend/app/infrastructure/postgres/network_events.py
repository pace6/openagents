"""Persist commands and reuse the existing general event poll queries."""

import json
import logging
import time
from dataclasses import replace

from app import cache
from app.business.network_events import CONTROL_EVENT, AgentCommand, NetworkEvent, NetworkEventPage
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, _scope_state
from app.models import EventRecord
from app.services.event_store import (
    Channel, EventMatch, Like, Order, PollMatch, PollScope, PollWindow, Projection,
    Since, WorkspaceEvents,
)


logger = logging.getLogger(__name__)


class PostgresNetworkEvents:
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


def _append_event(event: AgentCommand):
    store = _scope_state.get().store
    saved = replace(event, timestamp=max(event.timestamp, int(time.time() * 1000)))
    store.db.add(EventRecord(
        id=saved.id, network_id=store.workspace_id, type=saved.type,
        source=saved.source, target=saved.target, timestamp=saved.timestamp,
        payload=saved.payload, metadata_=saved.metadata, visibility=saved.visibility,
    ))
    store.db.flush()
    return saved


class PostgresAgentCommands:
    def __init__(self, work: PostgresUnitOfWork):
        self.work = work

    def append(self, command):
        saved = _append_event(command)
        self.work.write()
        return saved

    def feed_effect(self, saved):
        # The existing system command snapshot does not include visibility.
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


class PostgresStopHistory:
    def latest_human_post_at(self, room):
        return _scope_state.get().store.latest_timestamp(
            Channel(room), EventMatch(type="workspace.message.posted", source=Like("human:%")),
        )

    def commands_after(self, timestamp, limit):
        return _scope_state.get().store.read_events(
            WorkspaceEvents(), Since(timestamp, limit, Order.NEWEST_BY_TIME, inclusive=False),
            EventMatch(type=CONTROL_EVENT), Projection.PAYLOAD,
        )
