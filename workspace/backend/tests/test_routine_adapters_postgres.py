"""Persist Routine changes and staged messages through their driven ports."""

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.boundary import conversations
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
