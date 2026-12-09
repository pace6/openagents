"""Routine adapter cases for committed edits and nonblocking cancellation reads."""

import pytest

from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.services.agent_stream import ui_wake_channel
from tests.scheduler_helpers import delivery  # noqa: F401
from tests.test_scheduler_adapters import networks, routine_row  # noqa: F401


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
