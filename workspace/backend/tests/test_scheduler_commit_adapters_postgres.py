"""Scheduler transaction scopes against PostgreSQL without HTTP setup."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError, PendingRollbackError
from sqlalchemy.orm import Session

from app.infrastructure.postgres.approvals import PostgresApprovals
from app.infrastructure.postgres.conversations import PostgresUnitOfWork
from app.infrastructure.postgres.due_jobs import PostgresDueTick
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.infrastructure.postgres.watches import PostgresWatches, open_watch_scope
from app.models import AgentWatch, EventRecord, RoutineRecord, TimerRecord
from app.services import poll_queries
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import delivery  # noqa: F401
from tests.test_scheduler_adapters import message, networks, routine_row, timer_row, watch_row  # noqa: F401
from tests.test_scheduler_characterization_postgres import reject_write


NOW = datetime(2026, 12, 8, 5, tzinfo=timezone.utc)


def test_watch_commit_publishes_the_carried_timer_and_expiry_together(db, networks):
    """WatchWork.commit exposes the Watch expiry and the carried Timer in one commit."""
    here, _ = networks
    db.add_all([timer_row(here, "timer"), watch_row(here, "watch", expires_at=NOW)])
    db.commit()
    db.get(TimerRecord, "timer").status = "fired"
    db.add(message(here, "timer-post", 1, "system:timer", "Timer"))

    with open_watch_scope(db, protect_timer_writes=True):
        work = PostgresWatches()
        with work.expiry():
            db.get(AgentWatch, "watch").status = "expired"
            db.add(message(here, "watch-post", 2, "system:watch", "Watch"))
            db.flush()
            with Session(db.get_bind()) as reader:
                assert reader.get(TimerRecord, "timer").status == "active"
                assert reader.get(AgentWatch, "watch").status == "active"
                assert reader.scalars(select(EventRecord.id)).all() == []
            work.commit()

    with Session(db.get_bind()) as reader:
        assert reader.get(TimerRecord, "timer").status == "fired"
        assert reader.get(AgentWatch, "watch").status == "expired"
        assert set(reader.scalars(select(EventRecord.source))) == {"system:timer", "system:watch"}


@pytest.mark.parametrize("at_commit", [False, True], ids=["stamp-rejected", "commit-rejected"])
def test_routine_fire_rollback_keeps_prior_claim_and_discards_event_effects(db, pg, networks, monkeypatch, delivery,
                                                                           at_commit):
    """UnitOfWork.rollback recovers a failed post transaction without undoing the committed claim."""
    here, _ = networks
    due = NOW + timedelta(minutes=30)
    db.add(routine_row(here, "routine", next_fires_at=due))
    db.commit()
    cached = {}
    monkeypatch.setattr(poll_queries.cache, "get_bytes", cached.get)
    monkeypatch.setattr(poll_queries.cache, "set_bytes", lambda key, value, _ttl: cached.update({key: value}))
    before_head = poll_queries.poll_generation(here)
    before_effects = {name: list(value) for name, value in vars(delivery).items()}

    with open_routine_scope(db, here):
        work = PostgresUnitOfWork(schedule=None)
        work.open()
        work.write()
        db.add(message(here, "routine-post", 1, "system:routine", "Routine"))
        db.flush()
        with Session(pg) as reader:
            assert reader.get(EventRecord, "routine-post") is None
            assert reader.get(RoutineRecord, "routine").last_fired_at is None

        with reject_write(pg, "routines", "UPDATE", "NEW.last_fired_at IS NOT NULL", deferred=at_commit):
            with pytest.raises(DBAPIError, match="test rejected scheduler write"):
                db.execute(update(RoutineRecord).where(RoutineRecord.id == "routine").values(last_fired_at=NOW))
                work.commit()
            work.rollback()

    assert db.is_active and not db.in_transaction()
    with Session(pg) as reader:
        assert reader.get(EventRecord, "routine-post") is None
        stored = reader.get(RoutineRecord, "routine")
        assert (stored.next_fires_at, stored.last_fired_at) == (due, None)
    assert vars(delivery) == before_effects
    assert poll_queries.poll_generation(here) == before_head


def test_routine_work_commit_exposes_the_timer_even_when_the_claim_lost(db, networks):
    """UnitOfWork.commit persists the previously staged timer after a lost Routine claim."""
    here, _ = networks
    due = NOW + timedelta(minutes=40)
    db.add_all([timer_row(here, "timer"), watch_row(here, "watch", expires_at=NOW),
                routine_row(here, "routine", next_fires_at=due)])
    db.commit()

    with open_routine_scope(db, here):
        db.get(TimerRecord, "timer").status = "fired"
        db.add(message(here, "timer-post", 1, "system:timer", "Timer"))
        work = PostgresUnitOfWork(schedule=None)
        work.open()
        work.write()
        assert not PostgresRoutines().claim_due("routine", NOW, NOW + timedelta(minutes=30))
        work.commit()

    with Session(db.get_bind()) as reader:
        assert reader.get(TimerRecord, "timer").status == "fired"
        assert reader.get(AgentWatch, "watch").status == "active"
        routine = reader.get(RoutineRecord, "routine")
        assert (routine.next_fires_at, routine.last_fired_at) == (due, None)
        assert set(reader.scalars(select(EventRecord.source))) == {"system:timer"}


def test_due_tick_finishes_the_carried_timer_after_the_separate_approval_commit(db, pg, networks):
    """DueTick.finish commits the Timer after Approvals.due and the separate UnitOfWork.commit."""
    here, _ = networks
    db.add(timer_row(here, "timer"))
    db.commit()
    db.get(TimerRecord, "timer").status = "fired"
    db.add(message(here, "timer-post", 1, "system:timer", "Timer"))
    db.flush()

    with Session(pg) as approval, open_routine_scope(approval, here):
        work = PostgresUnitOfWork(schedule=None)
        work.open()
        assert PostgresApprovals().due(NOW) == []
        work.write()
        work.commit()

    with Session(pg) as reader:
        assert reader.get(TimerRecord, "timer").status == "active"
        assert reader.get(EventRecord, "timer-post") is None

    PostgresDueTick(db).finish()

    with Session(pg) as reader:
        assert reader.get(TimerRecord, "timer").status == "fired"
        assert reader.get(EventRecord, "timer-post").source == "system:timer"


def test_due_tick_finishing_an_unprotected_failed_watch_surfaces_the_transaction_error(db, networks):
    """DueTick.finish propagates the failed transaction when Watch had no carried timer."""
    here, _ = networks
    event = message(here, "watch-post", 1, "system:watch", "Watch")
    db.add(event)
    db.commit()

    tick = PostgresDueTick(db)
    with pytest.raises(DBAPIError):
        with tick.watch_expiry(protect_timer_writes=False):
            db.add(message(here, "watch-post", 2, "system:watch", "Different Watch"))
            db.flush()
    try:
        with pytest.raises(PendingRollbackError):
            tick.finish()
    finally:
        db.rollback()
