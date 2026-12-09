"""Read and write reaction facts in the caller's transaction."""

from functools import partial

from sqlalchemy import select

from app.business.reactions import LockedReactionMessage, ReactedBy, WakeAvailability
from app.infrastructure.postgres import access_resources
from app.infrastructure.postgres.conversations import _message, _scope_state
from app.models import Channel, CloudAgentConfig, MessageReaction, WorkspaceMember
from app.services.event_store import EventStore, RawEventIds, ReceiptId, RowConsistency, Service


class PostgresLoadedReaction:
    def __init__(self, db, row):
        self.db = db
        self.row = row

    def remove(self):
        self.db.delete(self.row)


class PostgresReactions:
    def lock_message(self, message_id):
        scope = _scope_state.get()
        store = EventStore(scope.store.db, scope.store.workspace_id, Service())
        row = store.get_events(RawEventIds((message_id,)), RowConsistency.FOR_UPDATE).get(message_id)
        if row is None:
            return None
        # This access in the old route occurred after commit, when the session expires the row.
        return LockedReactionMessage(_message(row), lambda: row.source)

    def can_view_room(self, name):
        store = _scope_state.get().store
        rooms = store.db.scalars(select(Channel).where(
            Channel.workspace_id == store.workspace_id, Channel.name == name, Channel.status != "deleted",
        ))
        return any(access_resources.can_view_channel(store.db, store.workspace_id, store.authority.principal, room)
                   for room in rooms)

    def existing(self, key):
        db = _scope_state.get().store.db
        row = db.get(MessageReaction, (key.message_id, key.email, key.emoji))
        return PostgresLoadedReaction(db, row) if row is not None else None

    def add(self, key):
        _scope_state.get().store.db.add(
            MessageReaction(event_id=key.message_id, user_email=key.email, emoji=key.emoji),
        )

    def people(self, message_ids):
        rows = _scope_state.get().store.db.scalars(select(MessageReaction).where(
            MessageReaction.event_id.in_(message_ids),
        ).order_by(MessageReaction.created_at, MessageReaction.user_email))
        return tuple(ReactedBy(row.event_id, row.emoji, row.user_email) for row in rows)


class BackgroundReactionWorker:
    def __init__(self, wake):
        self.wake = wake

    def schedule(self, workspace_id, key):
        _scope_state.get().schedule(partial(self.wake, workspace_id, key.message_id, key.email, key.emoji))


class PostgresReactionWakeFacts:
    def __init__(self, db, can_use_agent):
        self.db = db
        self._can_use_agent = can_use_agent
        self._member = None

    def message(self, workspace_id, message_id):
        row = EventStore(self.db, workspace_id, Service()).get_events(ReceiptId(message_id)).get(message_id)
        return _message(row) if row is not None else None

    def availability(self, workspace_id, agent):
        config = self.db.execute(select(CloudAgentConfig).where(
            CloudAgentConfig.workspace_id == workspace_id, CloudAgentConfig.agent_name == agent,
            CloudAgentConfig.status == "active",
        )).scalar_one_or_none()
        self._member = self.db.get(WorkspaceMember, (workspace_id, agent))
        return WakeAvailability(config is not None, self._member is not None)

    def can_use_agent(self, workspace_id, agent, person):
        principal = access_resources.resolve_message_sender(self.db, workspace_id, person)
        return principal is not None and self._can_use_agent(self.db, workspace_id, principal, self._member)
