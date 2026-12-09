"""Routine adapter cases for committed edits and nonblocking cancellation reads."""

from datetime import datetime, timezone

import pytest

from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.services.agent_stream import ui_wake_channel
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import delivery  # noqa: F401
from tests.test_scheduler_adapters import networks, routine_row  # noqa: F401


NOW = datetime(2026, 12, 8, 5, tzinfo=timezone.utc)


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
