"""Routine adapter cases for committed edits and nonblocking cancellation reads."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.business.routine_schedule import DailySchedule
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.models import RoutineRecord, TimerRecord
from app.services.agent_stream import ui_wake_channel
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import delivery  # noqa: F401
from tests.test_scheduler_adapters import networks, routine_row  # noqa: F401


NOW = datetime(2026, 12, 8, 5, tzinfo=timezone.utc)


def test_save_keeps_a_cancellation_committed_during_an_active_edit(db, networks, delivery):
    """Routines.save publishes the refresh and preserves a newer cancellation."""
    here, _ = networks
    db.add(routine_row(here, "routine"))
    db.commit()

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        active = routines.get("routine")
        with Session(db.get_bind()) as canceller:
            canceller.get(RoutineRecord, "routine").status = "cancelled"
            canceller.commit()
        delivery.events.clear()
        edited = replace(active, message="New task", context="Edited instructions")
        routines.save(edited, previous=active, supplied=("status",))
        db.commit()

    with Session(db.get_bind()) as reader:
        saved = reader.get(RoutineRecord, "routine")
        assert (saved.status, saved.message, saved.context) == ("cancelled", "New task", "Edited instructions")
    assert (ui_wake_channel(here), {"topics": ["routines"]}) in delivery.events


def test_save_keeps_a_concurrent_interval_beside_the_edited_daily_minute(db, networks):
    """Routines.save changes just the fields edited since the initial read."""
    here, _ = networks
    next_fire = NOW.replace(hour=9, minute=30)
    db.add(routine_row(here, "routine", schedule_hour=9, schedule_minute=0, schedule_interval_minutes=None))
    db.commit()

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        daily = routines.get("routine")
        with Session(db.get_bind()) as interval_edit:
            saved = interval_edit.get(RoutineRecord, "routine")
            saved.schedule_hour = saved.schedule_minute = None
            saved.schedule_interval_minutes = 15
            saved.next_fires_at = NOW + timedelta(minutes=15)
            interval_edit.commit()
        minute_edit = replace(daily, message="New task", next_fires_at=next_fire,
                              schedule=DailySchedule(9, 30), stored_schedule=None)
        routines.save(minute_edit, previous=daily)
        db.commit()

    with Session(db.get_bind()) as reader:
        saved = reader.get(RoutineRecord, "routine")
        assert (saved.schedule_hour, saved.schedule_minute, saved.schedule_days, saved.schedule_interval_minutes) == (
            None, 30, None, 15,
        )
        assert (saved.message, saved.next_fires_at) == ("New task", next_fire)


def test_for_cancel_does_not_lock_the_active_row(db, networks):
    """Routines.for_cancel lets a second caller read the same active Routine."""
    here, _ = networks
    db.add(routine_row(here, "routine"))
    db.commit()

    with open_routine_scope(db, here):
        first = PostgresRoutines().for_cancel("routine")
        with Session(db.get_bind()) as second, open_routine_scope(second, here):
            second.execute(text("SET LOCAL lock_timeout = '500ms'"))
            another = PostgresRoutines().for_cancel("routine")
        assert first.status == another.status == "active"


def test_get_preserves_the_mixed_schedule_saved_by_racing_edits(db, networks):
    """Routines.get projects both nullable schedule columns from the stored row."""
    here, _ = networks
    next_fire = NOW.replace(hour=9, minute=30)
    db.add(routine_row(here, "routine", schedule_minute=30, schedule_interval_minutes=15, next_fires_at=next_fire))
    db.commit()

    with open_routine_scope(db, here):
        routine = PostgresRoutines().get("routine")

    assert routine.next_fires_at == next_fire
    assert (routine.schedule_fields.hour, routine.schedule_fields.minute,
            routine.schedule_fields.days, routine.schedule_fields.interval_minutes) == (None, 30, None, 15)


@pytest.mark.parametrize("supplied", [("status",), ()], ids=["supplied-status", "empty"])
def test_noop_routine_save_refreshes_only_when_an_unchanged_field_was_supplied(db, networks, delivery, supplied):
    """Routines.save dirties a no-op edit only when an unchanged field was explicitly supplied."""
    here, _ = networks
    db.add(routine_row(here, "routine"))
    db.commit()
    delivery.events.clear()

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        original = routines.get("routine")
        routines.save(original, previous=original, supplied=supplied)
        db.commit()

    hints = [payload for channel, payload in delivery.events if channel == ui_wake_channel(here)]
    assert hints == ([{"topics": ["routines"]}] if supplied else [])


def test_timer_cancel_persists_the_status_of_the_selected_row(db, networks):
    """Timers.set_status persists a cancellation for the returned timer record."""
    from app.infrastructure.postgres.timers import PostgresTimers
    from tests.test_scheduler_adapters import timer_row

    here, _ = networks
    db.add(timer_row(here, "timer", channel_name="nonexistent", created_by="unverified", delay_seconds=86_400))
    db.commit()

    with open_routine_scope(db, here):
        timers = PostgresTimers()
        timer = timers.cancellation_target("timer")
        timers.set_status(timer, "cancelled")
        db.commit()

    with Session(db.get_bind()) as reader:
        assert reader.get(TimerRecord, "timer").status == "cancelled"
