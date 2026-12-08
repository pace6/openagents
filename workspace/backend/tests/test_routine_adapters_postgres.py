"""Persist Routine changes and staged messages through their driven ports."""

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.boundary import conversations
from app.business.routine_schedule import DailySchedule, IntervalSchedule
from app.business.scheduling import RoutinePost
from app.infrastructure.postgres.room_messages import open_room_post_scope
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.infrastructure.postgres.scheduled_messages import PostgresScheduledMessages
from app.models import Channel, ChannelMember, EventRecord, RoutineRecord, WorkspaceMember
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_scheduler_adapters import networks, routine_row  # noqa: F401


NOW = datetime(2026, 12, 8, 5, tzinfo=timezone.utc)
QUEUE = "routines:agent-alpha"


def test_routine_save_links_the_source_and_persists_written_context(db, networks):
    """Routines.save saves the new link and context without changing the queue or schedule."""
    here, _ = networks
    db.add(routine_row(here, "routine", next_fires_at=NOW, source_channel_name=None))
    db.commit()
    context = "Also check Discord. Always include the launch link."

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        before = routines.get("routine")
        routines.save(replace(before, source_channel_name="origin", context=context), previous=before)
        db.commit()

    with Session(db.get_bind()) as reader:
        row = reader.get(RoutineRecord, "routine")
        assert (row.source_channel_name, row.context, row.channel_name, row.next_fires_at) == (
            "origin", context, QUEUE, NOW,
        )


@pytest.mark.asyncio
async def test_routine_stage_records_the_run_and_source_in_the_queue(db, networks):
    """ScheduledWorkspace.stage saves the Routine fire in its queue with its readback keys."""
    here, _ = networks
    db.add(WorkspaceMember(workspace_id=here, agent_name="agent-alpha", agent_type="claude"))
    queue = Channel(workspace_id=here, name=QUEUE, title="Routine queue", visibility="public")
    db.add(queue)
    db.flush()
    db.add(ChannelMember(channel_id=queue.id, agent_name="agent-alpha"))
    db.commit()

    rooms, _, _, schedule = conversations._staging
    adapter = PostgresScheduledMessages(rooms, open_room_post_scope, schedule)
    with open_routine_scope(db, here):
        workspace = adapter.workspace(here)
        await workspace.stage(RoutinePost(here, QUEUE, "agent-alpha", "Run", "routine", "origin"))
        db.commit()

    with Session(db.get_bind()) as reader:
        fire, = reader.scalars(select(EventRecord).where(EventRecord.network_id == here))
        assert (fire.source, fire.target) == ("system:routine", f"channel/{QUEUE}")
        assert fire.payload["routine_id"] == "routine"
        assert fire.payload["source_channel"] == "origin"



def test_routine_save_advances_the_due_time_and_keeps_the_interval(db, networks):
    """Routines.save persists the timestamp queued by run-now."""
    here, _ = networks
    db.add(routine_row(here, "routine", schedule_interval_minutes=60))
    db.commit()
    now = datetime(2026, 12, 8, 4, 55, tzinfo=timezone.utc)

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        before = routines.get("routine")
        routines.save(replace(before, next_fires_at=now), previous=before)
        db.commit()

    with Session(db.get_bind()) as reader:
        row = reader.get(RoutineRecord, "routine")
        assert (row.next_fires_at, row.schedule_interval_minutes) == (now, 60)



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
], ids=["daily-to-interval", "interval-to-daily"])
def test_routine_save_replaces_the_schedule_fields(db, networks, before, after, expected):
    """Routines.save clears the old mode's columns when a Routine changes schedule."""
    here, _ = networks
    db.add(routine_row(here, "routine", schedule_hour=before.hour, schedule_minute=before.minute,
                       schedule_days=before.days, schedule_interval_minutes=before.interval_minutes))
    db.commit()

    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        current = routines.get("routine")
        routines.save(replace(current, schedule=after, stored_schedule=None), previous=current)
        db.commit()

    with Session(db.get_bind()) as reader:
        row = reader.get(RoutineRecord, "routine")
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
