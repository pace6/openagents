"""Persist changes to room state in the current unit of work."""

from sqlalchemy import select

from app.infrastructure.postgres.conversations import _scope_state
from app.models import Channel


class PostgresRooms:
    def reassign_master(self, removed, successor):
        store = _scope_state.get().store
        rooms = store.db.execute(select(Channel).where(
            Channel.workspace_id == store.workspace_id,
            Channel.master_agent == removed,
        )).scalars().all()
        for room in rooms:
            room.master_agent = successor
        store.db.flush()
