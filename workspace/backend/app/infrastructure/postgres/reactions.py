"""Read and write reaction facts in the caller's transaction."""

from functools import partial

from sqlalchemy import select

from app.business.reactions import ReactedBy
from app.infrastructure.postgres import access_resources
from app.infrastructure.postgres.conversations import _scope_state
from app.models import CloudAgentConfig, MessageReaction


class PostgresLoadedReaction:
    def __init__(self, db, row):
        self.db = db
        self.row = row

    def remove(self):
        self.db.delete(self.row)


class PostgresReactions:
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
    def availability(self, workspace_id, agent):
        db = _scope_state.get().store.db
        config = db.execute(select(CloudAgentConfig).where(
            CloudAgentConfig.workspace_id == workspace_id, CloudAgentConfig.agent_name == agent,
            CloudAgentConfig.status == "active",
        )).scalar_one_or_none()
        return config is not None

    def sender(self, workspace_id, source):
        return access_resources.resolve_message_sender(_scope_state.get().store.db, workspace_id, source)
