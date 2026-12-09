"""Check that a contended assistant note does not stall the next effects batch."""

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.infrastructure.postgres.conversations import PostgresUnitOfWork, open_read_scope
from app.models import Channel, ChannelMember, EventRecord, Workspace
from app.read_composition import schedule_effects
from app.services import virtual_rooms
from tests.test_assistant_notes import RedisRecords


@pytest.fixture
def assignment(postgres_scratch, monkeypatch):
    engine, _ = postgres_scratch
    sessions = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr("app.database.SessionLocal", sessions)
    clock = [virtual_rooms.now_ms()]
    redis = RedisRecords(clock)
    monkeypatch.setattr(virtual_rooms, "_redis", lambda: redis)
    wid, anchor, note = (str(uuid4()) for _ in range(3))
    room = virtual_rooms.VirtualRoom(
        virtual_rooms.new_name(anchor, "agent"), "source", anchor, "owner@example.test", "agent", note, clock[0],
    )
    with sessions.begin() as db:
        db.add(Workspace(id=wid, name="Lock checks"))
        db.flush()
        channel = Channel(workspace_id=wid, name=room.source, status="active")
        db.add(channel)
        db.flush()
        db.add(ChannelMember(channel_id=channel.id, agent_name=room.bot))
        db.add(EventRecord(
            id=anchor, network_id=wid, type="workspace.message.posted", source="human:owner@example.test",
            target=f"channel/{room.source}", timestamp=clock[0] - 1, payload={"content": "Original"},
            metadata_={virtual_rooms.ASSISTANTS: {room.bot: {"display_name": "Agent", "delivered": False}}},
        ))
        db.add(EventRecord(
            id=note, network_id=wid, type="workspace.message.posted", source="human:owner@example.test",
            target=room.target, timestamp=clock[0], payload={"content": "Private note"},
        ))
    return sessions, wid, room


def _anchor_lock(room):
    return select(EventRecord.id).where(EventRecord.id == room.anchor).with_for_update(nowait=True)


@pytest.mark.liveness
def test_contended_touch_logs_and_the_real_worker_runs_the_next_batch(
    assignment, monkeypatch, caplog, inline_conversation_effects,
):
    sessions, wid, room = assignment
    assert virtual_rooms.save(wid, room, create=True)
    monkeypatch.setattr("app.read_composition._effects.submit", inline_conversation_effects)
    seen = []
    work = PostgresUnitOfWork(schedule_effects)
    try:
        with sessions() as holder, sessions() as request:
            assert holder.scalar(_anchor_lock(room)) == room.anchor
            with open_read_scope(request, wid):
                work.open()
                work.after_commit(lambda: virtual_rooms.touch_confirmed_read(wid, room.name, room.bot, room.note))
                work.commit()
                work.open()
                work.after_commit(lambda: seen.append("next batch"))
                work.commit()
            fence = inline_conversation_effects(lambda: None)
            fence.result(timeout=4)
            assert seen == ["next batch"]
            assert "Skipped assistant note read touch because its source lock timed out" in caplog.text
            assert virtual_rooms.find(wid, room.name).touched is None
    finally:
        # If the assertion or timeout fails, release the lock above and drain
        # the real worker before PostgreSQL and the Redis fixture are torn down.
        inline_conversation_effects(lambda: None).result(timeout=4)
