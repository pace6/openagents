"""Adapter contracts for transaction claims and the room append timestamp."""

import pytest
from sqlalchemy import text

from app.business.conversations import Message
from app.infrastructure.postgres.conversations import PostgresMessages, PostgresUnitOfWork, open_read_scope
from app.models import Channel, EventRecord
from tests.test_scheduler_adapters import networks  # noqa: F401


@pytest.mark.postgres
def test_claim_key_holds_the_existing_postgresql_advisory_lock(db):
    """Messages.claim_key uses PostgreSQL's transaction advisory lock and its existing signed key."""
    workspace = "4c829f83-4c48-4b06-b069-b2a28014ed9d"
    with open_read_scope(db, workspace):
        PostgresMessages(PostgresUnitOfWork(lambda _: None)).claim_key("openagents:agent-alpha", "retry")

    # This signed 64-bit number is the one used by the previous delivery adapter.
    expected = -2873697806710549846
    mode = db.execute(text("""
        SELECT mode FROM pg_locks
        WHERE pid = pg_backend_pid() AND locktype = 'advisory' AND objsubid = 1 AND granted
          AND classid::bigint = :upper AND objid::bigint = :lower
    """), {"upper": (expected >> 32) & 0xFFFFFFFF, "lower": expected & 0xFFFFFFFF}).scalar_one()
    assert mode == "ExclusiveLock"


def test_append_keeps_the_later_timestamp_and_updates_room_activity(db, networks):
    """RoomMessageStore.append persists a caller's later time on both the message and the room."""
    workspace, _ = networks
    room = Channel(workspace_id=workspace, name="delivery-room", last_event_at=1)
    db.add(room)
    db.flush()
    timestamp = 4_000_000_000_000
    message = Message("parent-append", workspace, "workspace.message.posted", "openagents:agent-alpha",
                      f"channel/{room.name}", timestamp, {"content": "Complete answer"}, {}, "channel")
    with open_read_scope(db, workspace):
        work = PostgresUnitOfWork(lambda _: None)
        work.open()
        PostgresMessages(work).append(message)
        work.commit()

    assert db.get(EventRecord, message.id).timestamp == timestamp
    assert db.get(Channel, room.id).last_event_at == timestamp
