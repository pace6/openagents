"""Event history used by the Room Stop rule."""

from app.business.network_events import CONTROL_EVENT
from app.infrastructure.postgres.conversations import _scope_state
from app.services.event_store import (
    Channel, EventMatch, EventStore, Like, Order, Projection, Since, WorkspaceEvents,
)


class PostgresStopHistory:
    def __init__(self, store: EventStore | None = None):
        self._store = store

    @property
    def store(self) -> EventStore:
        return self._store if self._store is not None else _scope_state.get().store

    def latest_human_post_at(self, room):
        return self.store.latest_timestamp(
            Channel(room), EventMatch(type="workspace.message.posted", source=Like("human:%")),
        )

    def commands_after(self, timestamp, limit):
        return self.store.read_events(
            WorkspaceEvents(), Since(timestamp, limit, Order.NEWEST_BY_TIME, inclusive=False),
            EventMatch(type=CONTROL_EVENT), Projection.PAYLOAD,
        )
