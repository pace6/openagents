"""PostgreSQL scheduler writes, loaded facts, and commit behavior at driven ports."""

from datetime import datetime, timedelta, timezone
from gc import collect
from json import loads

import pytest
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.orm import Session

from app.infrastructure.postgres.due_jobs import PostgresDueTick
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.infrastructure.postgres.scheduled_messages import PostgresScheduledMessages
from app.infrastructure.postgres.timers import PostgresTimers
from app.infrastructure.postgres.watches import PostgresWatches, open_watch_scope
from app.models import AgentWatch, EventRecord, RoutineRecord, TimerRecord, Workspace
from app.services import agent_stream, poll_queries
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_scheduler_adapters import message, networks, routine_row, timer_row, watch_row  # noqa: F401


NOW = datetime(2026, 12, 8, 5, tzinfo=timezone.utc)


def test_stamp_fire_persists_the_routine_receipt(db, networks):
    """Routines.stamp_fire updates the stored last fire after the claim."""
    here, _ = networks
    due = NOW + timedelta(hours=1)
    db.add(routine_row(here, "routine", next_fires_at=due))
    db.commit()

    with open_routine_scope(db, here):
        PostgresRoutines().stamp_fire("routine", NOW)
        db.commit()

    with Session(db.get_bind()) as reader:
        row = reader.get(RoutineRecord, "routine")
        assert (row.last_fired_at, row.next_fires_at) == (NOW, due)


@pytest.mark.parametrize("last", ["cancelled", "fired"])
def test_timer_status_uses_the_status_loaded_by_each_writer(db, networks, last):
    """Timers.set_status saves a late writer's transition from its captured active row."""
    here, _ = networks
    db.add(timer_row(here, "timer"))
    db.commit()
    first = "fired" if last == "cancelled" else "cancelled"

    def load(adapter, outcome):
        return adapter.cancellation_target("timer") if outcome == "cancelled" else adapter.due(NOW)[0]

    timers = PostgresTimers()
    with open_routine_scope(db, here):
        late_snapshot = load(timers, last)
        with Session(db.get_bind()) as early, open_routine_scope(early, here):
            early_snapshot = load(timers, first)
            timers.set_status(early_snapshot, first)
            early.commit()
        with Session(db.get_bind()) as reader:
            assert reader.get(TimerRecord, "timer").status == first
        timers.set_status(late_snapshot, last)
        db.commit()

    with Session(db.get_bind()) as reader:
        assert reader.get(TimerRecord, "timer").status == last


def test_due_tick_finishes_timer_commit_before_a_recovered_watch_error(db, networks):
    """DueTick.finish commits the carried writes before surfacing a recovered error."""
    here, _ = networks
    db.add(timer_row(here, "timer"))
    db.commit()
    db.get(TimerRecord, "timer").status = "fired"
    db.add(message(here, "timer-post", 1, "system:timer", "Timer"))

    tick = PostgresDueTick(db)
    failed = PendingRollbackError("Watch insert failed")
    with pytest.raises(PendingRollbackError):
        with tick.watch_expiry(protect_timer_writes=True):
            raise failed
    with pytest.raises(PendingRollbackError) as error:
        tick.finish()
    assert error.value is failed
    with Session(db.get_bind()) as reader:
        assert reader.get(TimerRecord, "timer").status == "fired"
        assert reader.get(EventRecord, "timer-post") is not None


def test_watch_expiry_rollback_keeps_only_the_carried_timer_poll_effects(db, networks, monkeypatch):
    """WatchWork.rollback restores the caller's poll heads and agent wakes after a protected savepoint."""
    here, other = networks
    cached = {}
    monkeypatch.setattr(poll_queries.cache, "get_bytes", cached.get)
    monkeypatch.setattr(poll_queries.cache, "set_bytes", lambda key, value, _ttl: cached.update({key: value}))
    wakes = []
    channels = {agent_stream.wake_channel(here), agent_stream.wake_channel(other)}

    def publish(channel, payload):
        if channel in channels:
            wakes.append((channel, loads(payload)))

    monkeypatch.setattr(agent_stream.cache, "publish_event", publish)
    timer_head, watch_head = poll_queries.poll_generation(here), poll_queries.poll_generation(other)
    db.add_all([timer_row(here, "timer"), watch_row(other, "watch", expires_at=NOW)])
    db.commit()

    db.get(TimerRecord, "timer").status = "fired"
    db.add(message(here, "timer-post", 1, "system:timer", "Timer"))
    db.flush()
    with open_watch_scope(db, protect_timer_writes=True):
        with pytest.raises(PendingRollbackError):
            with PostgresWatches().expiry():
                db.get(AgentWatch, "watch").status = "expired"
                db.add(message(other, "watch-post", 2, "system:watch", "Watch"))
                db.flush()
                db.add(message(other, "watch-post", 3, "system:watch", "Duplicate Watch"))
                db.flush()
        db.commit()

    with Session(db.get_bind()) as reader:
        assert reader.get(TimerRecord, "timer").status == "fired"
        assert reader.get(AgentWatch, "watch").status == "active"
        assert reader.get(EventRecord, "timer-post") is not None
        assert reader.get(EventRecord, "watch-post") is None
    assert poll_queries.poll_generation(here) != timer_head
    assert poll_queries.poll_generation(other) == watch_head
    assert wakes == [(agent_stream.wake_channel(here), {"m": ["system:timer"]})]


def test_scheduled_workspace_stays_loaded_through_a_carried_timer(db, networks):
    """ScheduledMessages.workspace holds the loaded Workspace for the later expiry read."""
    here, _ = networks
    with open_routine_scope(db, here):
        assert PostgresScheduledMessages(None, None, None).workspace(here) is not None
        collect()
        with Session(db.get_bind()) as writer:
            writer.get(Workspace, here).status = "deleted"
            writer.commit()
        assert db.get(Workspace, here).status != "deleted"


def test_scheduled_routine_guard_distinguishes_the_loaded_workspace_from_a_fresh_scope(db, networks):
    """ScheduledWorkspace.event_write_allowed uses the Workspace read before checking the queue."""
    here, _ = networks
    db.get(Workspace, here).password_hash = "test-token"
    db.commit()
    with open_routine_scope(db, here):
        target = PostgresScheduledMessages(None, None, None).workspace(here)
        with Session(db.get_bind()) as writer:
            writer.get(Workspace, here).status = "deleted"
            writer.commit()
        assert target.event_write_allowed()

    with Session(db.get_bind()) as fresh, open_routine_scope(fresh, here):
        current = PostgresScheduledMessages(None, None, None).workspace(here)
        assert current is not None and not current.event_write_allowed()
