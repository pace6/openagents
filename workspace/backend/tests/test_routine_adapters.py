"""Persist Routine changes and staged messages through their driven ports."""

from dataclasses import replace

import pytest
from sqlalchemy.orm import Session

from app.business.routine_schedule import DailySchedule, IntervalSchedule, StoredSchedule
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.models import Channel, RoutineRecord
from tests.test_scheduler_adapters import networks, routine_row  # noqa: F401


QUEUE = "routines:agent-alpha"


def test_rooms_room_finds_the_existing_routine_queue(db, networks):
    """Rooms.room resolves the agent's queue among the Workspace's named rooms."""
    from app.infrastructure.postgres.rooms import PostgresRooms

    here, _ = networks
    queue = Channel(workspace_id=here, name=QUEUE, title="Routine queue", visibility="public")
    db.add_all([queue, Channel(workspace_id=here, name="origin", title="Origin", visibility="public")])
    db.commit()

    with open_routine_scope(db, here):
        assert PostgresRooms().room(QUEUE).id == queue.id



@pytest.mark.parametrize(("before", "after", "expected"), [
    (DailySchedule(8, 30, [0, 1]), IntervalSchedule(30), (None, None, None, 30)),
    (IntervalSchedule(30), DailySchedule(9, 15), (9, 15, None, None)),
    (StoredSchedule(None, 30, None, 15), IntervalSchedule(20), (None, None, None, 20)),
], ids=["daily-to-interval", "interval-to-daily", "repair-interval"])
def test_routine_save_replaces_the_schedule_fields(db, networks, before, after, expected):
    """Routines.save persists a rename and clears stale schedule columns from the stored row."""
    here, _ = networks
    db.add(routine_row(here, "routine", schedule_hour=before.hour, schedule_minute=before.minute,
                       schedule_days=before.days, schedule_interval_minutes=before.interval_minutes))
    db.commit()

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        current = routines.get("routine")
        routines.save(replace(current, name="Renamed routine", schedule=after, stored_schedule=None), previous=current)
        db.commit()

    with Session(db.get_bind()) as reader:
        row = reader.get(RoutineRecord, "routine")
        assert row.name == "Renamed routine"
        assert (row.schedule_hour, row.schedule_minute, row.schedule_days, row.schedule_interval_minutes) == expected



def test_routine_save_updates_the_agent_and_queue(db, networks):
    """Routines.save keeps the new owner and execution queue of the same Routine."""
    here, _ = networks
    db.add(routine_row(here, "routine", schedule_interval_minutes=30))
    db.commit()

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        current = routines.get("routine")
        routines.save(replace(current, created_by="agent-beta", channel_name="routines:agent-beta"), previous=current)
        db.commit()

    with Session(db.get_bind()) as reader:
        row = reader.get(RoutineRecord, "routine")
        assert (row.created_by, row.channel_name) == ("agent-beta", "routines:agent-beta")
