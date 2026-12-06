"""Check source locks using separate PostgreSQL transactions."""

from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.boundary.conversations import conversation_reads
from app.business.conversations import AssistantHistory
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, open_read_scope
from app.models import Channel, ChannelMember, EventRecord, Workspace
from app.read_composition import schedule_effects
from app.services import virtual_rooms
from app.services.access_model import Principal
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


@pytest.mark.parametrize("outcome", ["gone", "different-note", "awaiting-completion", "gone-at-completion"])
def test_confirmation_releases_its_anchor_on_early_return(assignment, monkeypatch, outcome):
    sessions, wid, room = assignment
    if outcome == "awaiting-completion":
        room = replace(room, confirm_on_completion=True)
    assert virtual_rooms.save(wid, room, create=True)

    find = virtual_rooms.find
    checks = 0
    lock_observed = False
    completion = outcome == "gone-at-completion"

    def find_after_lock(workspace_id, name):
        nonlocal checks, lock_observed
        checks += 1
        if checks == (2 if completion else 3):
            with sessions() as contender:
                with pytest.raises(OperationalError) as locked:
                    contender.scalar(_anchor_lock(room))
                assert getattr(locked.value.orig, "pgcode", None) == "55P03" or getattr(
                    locked.value.orig, "sqlstate", None,
                ) == "55P03"
            lock_observed = True
            if outcome in ("gone", "gone-at-completion"):
                return None
            if outcome == "different-note":
                return replace(room, note="a-different-note")
        return find(workspace_id, name)

    monkeypatch.setattr(virtual_rooms, "find", find_after_lock)
    with sessions() as request:
        with conversation_reads(request, wid, viewer=Principal("agent", agent_name=room.bot)) as reads:
            if completion:
                assert reads.complete_assistant_read(room.name, room.bot, room.note) is False
            else:
                page = reads.read_room(AssistantHistory(room.name, 19, 10))
                assert (page is not None) == (outcome == "awaiting-completion")
        assert lock_observed
        assert not request.in_transaction()
        # Check before closing the request session. Its cleanup must not be
        # what releases the lock.
        with sessions() as contender:
            assert contender.scalar(_anchor_lock(room)) == room.anchor
    assert find(wid, room.name).touched is None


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
