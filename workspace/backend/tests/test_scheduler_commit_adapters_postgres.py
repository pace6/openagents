"""Scheduler transaction scopes against PostgreSQL without HTTP setup."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, PendingRollbackError
from sqlalchemy.orm import Session

from app.business.rooms import RoomDraft
from app.business.routine_schedule import IntervalSchedule
from app.infrastructure.postgres.approvals import PostgresApprovals
from app.infrastructure.postgres.conversations import PostgresUnitOfWork
from app.infrastructure.postgres.due_jobs import PostgresDueTick
from app.infrastructure.postgres.rooms import PostgresRooms
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.infrastructure.postgres.watches import PostgresWatches, PostgresWatchSubjects, open_watch_scope
from app.models import AgentWatch, Channel, ChannelMember, EventRecord, RoutineRecord, TimerRecord, Workspace
from app.services import poll_queries
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import delivery, wait_for_blocked_writer  # noqa: F401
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


def test_watch_workspace_state_reads_the_retained_workspace(db, networks):
    """WatchSubjects.workspace_state uses the Workspace already loaded in the tick."""
    here, _ = networks
    loaded = db.get(Workspace, here)
    assert loaded.status != "deleted"
    with Session(db.get_bind()) as writer:
        writer.get(Workspace, here).status = "deleted"
        writer.commit()
    with open_watch_scope(db):
        assert PostgresWatchSubjects().workspace_state(here) == "available"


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


@pytest.mark.parametrize(("status", "interval"), [("paused", 60), ("active", 120)], ids=["resume", "reschedule"])
def test_run_now_waits_for_the_edit_and_reads_the_committed_row(db, pg, networks, status, interval):
    """Routines.lock_for_run waits for the edit and returns it before run-now stages its update."""
    here, _ = networks
    db.add(routine_row(here, "routine", status=status))
    db.commit()
    edited_due = NOW + timedelta(minutes=interval)
    staged, release = Event(), Event()

    def queue_run():
        with Session(pg) as runner, open_routine_scope(runner, here):
            routines = PostgresRoutines()
            current = routines.lock_for_run("routine")
            assert (current.status, current.schedule, current.created_by, current.message) == (
                "active", IntervalSchedule(interval), "alternate", "Check the report again",
            )
            routines.save(replace(current, next_fires_at=NOW), previous=current)
            runner.flush()
            staged.set()
            assert release.wait(5)
            runner.commit()

    with Session(pg) as editor, open_routine_scope(editor, here), ThreadPoolExecutor(1) as workers:
        routines = PostgresRoutines()
        before = routines.get("routine")
        routines.save(replace(before, status="active", created_by="alternate", channel_name="routines:alternate",
                              message="Check the report again", schedule=IntervalSchedule(interval),
                              stored_schedule=None, next_fires_at=edited_due), previous=before)
        editor.flush()
        holder = editor.scalar(text("SELECT pg_backend_pid()"))
        queued = workers.submit(queue_run)
        try:
            wait_for_blocked_writer(pg, holder, "%FROM routines%FOR UPDATE%", queued)
            editor.commit()
            assert staged.wait(5)
            with Session(pg) as reader:
                item = reader.get(RoutineRecord, "routine")
                assert (item.status, item.created_by, item.message, item.schedule_interval_minutes,
                        item.next_fires_at) == (
                    "active", "alternate", "Check the report again", interval, edited_due,
                )
        finally:
            editor.rollback()
            release.set()
        queued.result(timeout=5)

    with Session(pg) as reader:
        item = reader.get(RoutineRecord, "routine")
        assert (item.next_fires_at, item.schedule_interval_minutes, item.channel_name) == (
            NOW, interval, "routines:alternate",
        )


def test_room_create_flushes_the_pending_routine_task_before_context_preparation(db, pg, networks):
    """Rooms.create flushes Routines.save before context; Rooms.add_agent and UnitOfWork.commit finish the edit."""
    here, _ = networks
    db.add(routine_row(here, "routine", message="Inspect the queue", context="Use the saved instructions."))
    db.commit()
    draft = RoomDraft("routines:alternate", "alternate", False, "system:routine",
                      "alternate", None, "public", None, False, None)

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        before = routines.get("routine")
        routines.save(replace(before, message="Check the report again"), previous=before)
        queue = PostgresRooms().create(draft)
        fields = (RoutineRecord.created_by, RoutineRecord.channel_name, RoutineRecord.message, RoutineRecord.context)
        with db.no_autoflush:
            saved = db.execute(select(*fields).where(RoutineRecord.id == before.id)).one()
        assert tuple(saved) == ("agent-alpha", "routines:agent-alpha", "Check the report again", "Use the saved instructions.")
        queue_id = queue.id
        with Session(pg) as reader:
            assert reader.get(Channel, queue_id) is None
            assert reader.get(RoutineRecord, before.id).message == "Inspect the queue"
            with pytest.raises(OperationalError, match="could not obtain lock"):
                reader.execute(select(RoutineRecord.id).where(RoutineRecord.id == before.id).with_for_update(nowait=True))
        PostgresRooms().add_agent(queue_id, "alternate")
        staged = replace(before, message="Check the report again")
        routines.save(replace(staged, created_by="alternate", channel_name="routines:alternate",
                              context="New instructions"), previous=staged)
        work = PostgresUnitOfWork(schedule=None)
        work.open()
        work.write()
        work.commit()

    with Session(pg) as reader:
        room = reader.get(Channel, queue_id)
        assert (room.name, room.title, room.visibility) == ("routines:alternate", "alternate", "public")
        assert reader.get(ChannelMember, (queue_id, "alternate")) is not None
        routine = reader.get(RoutineRecord, "routine")
        assert (routine.created_by, routine.channel_name, routine.message, routine.context) == (
            "alternate", "routines:alternate", "Check the report again", "New instructions",
        )


def test_rooms_create_waits_for_the_queue_that_is_being_created(db, pg, networks):
    """Rooms.create waits on the held unique key and refuses a duplicate queue."""
    here, _ = networks
    draft = RoomDraft("routines:alternate", "alternate", False, "system:routine",
                      "alternate", None, "public", None, False, None)

    def competing_queue():
        with Session(pg) as other, open_routine_scope(other, here):
            PostgresRooms().create(draft)
            other.commit()

    with Session(pg) as first, open_routine_scope(first, here), ThreadPoolExecutor(1) as workers:
        room = PostgresRooms().create(draft)
        saved_id = room.id
        holder = first.scalar(text("SELECT pg_backend_pid()"))
        competing = workers.submit(competing_queue)
        try:
            wait_for_blocked_writer(pg, holder, "INSERT INTO channels %", competing)
            first.commit()
        finally:
            first.rollback()
        with pytest.raises(IntegrityError) as error:
            competing.result(timeout=5)
        assert error.value.orig.pgcode == "23505"

    with Session(pg) as reader:
        assert reader.scalars(select(Channel.id).where(Channel.workspace_id == here, Channel.name == draft.name)).all() == [saved_id]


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
