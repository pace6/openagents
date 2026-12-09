"""Scheduler transaction scopes without HTTP setup."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, PendingRollbackError
from sqlalchemy.orm import Session

from app.infrastructure.postgres.approvals import PostgresApprovals
from app.infrastructure.postgres.conversations import PostgresUnitOfWork
from app.infrastructure.postgres.due_jobs import PostgresDueTick
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.infrastructure.postgres.watches import PostgresWatches, open_watch_scope
from app.models import AgentWatch, EventRecord, RoutineRecord, TimerRecord
from tests.test_scheduler_adapters import message, networks, routine_row, timer_row, watch_row  # noqa: F401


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


def test_due_tick_finishes_the_carried_timer_after_the_separate_approval_commit(db, engine, networks):
    """DueTick.finish commits the Timer after Approvals.due and the separate UnitOfWork.commit."""
    here, _ = networks
    db.add(timer_row(here, "timer"))
    db.commit()
    db.get(TimerRecord, "timer").status = "fired"
    db.add(message(here, "timer-post", 1, "system:timer", "Timer"))
    db.flush()

    with Session(engine) as approval, open_routine_scope(approval, here):
        work = PostgresUnitOfWork(schedule=None)
        work.open()
        assert PostgresApprovals().due(NOW) == []
        work.write()
        work.commit()

    with Session(engine) as reader:
        assert reader.get(TimerRecord, "timer").status == "active"
        assert reader.get(EventRecord, "timer-post") is None

    PostgresDueTick(db).finish()

    with Session(engine) as reader:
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
