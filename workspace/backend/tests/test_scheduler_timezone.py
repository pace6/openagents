# -*- coding: utf-8 -*-
"""The scheduler must survive a database that stores datetimes without a zone.

SQLite has no timestamptz, so a dev database used to hand back naive values
while the scheduler compared them against an aware `datetime.now(timezone.utc)`.
The routines' atomic claim raised TypeError every cycle and the timer loop
swallowed it, so no routine ever fired locally. (Timers survived — they fire
earlier in the same pass and set status on the loaded row instead of running a
criteria UPDATE — which is why the failure looked routine-specific.) The API
also serialized those naive values without an offset, which browsers read as
local time, so a routine created a minute ago showed up as overdue.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import Channel, EventRecord, RoutineRecord, TimerRecord, Workspace


def _due_routine(db, workspace, minutes_overdue=1):
    workspace_id = workspace["id"]
    db.add(Channel(
        workspace_id=workspace_id, name="routines:agent-alpha", title="agent-alpha",
        master_agent="agent-alpha", created_by="system:routine", status="active",
    ))
    routine = RoutineRecord(
        id=str(uuid.uuid4()), workspace_id=workspace_id,
        channel_name="routines:agent-alpha", created_by="agent-alpha",
        name="Send the report", message="send it",
        schedule_interval_minutes=3,
        next_fires_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_overdue),
        status="active",
    )
    db.add(routine)
    db.commit()
    return routine.id


def _run_fire_due(monkeypatch, session_factory):
    """Run the scheduler's firing pass against the test database."""
    import app.database as database
    from app.boundary.jobs import run_due_pass

    monkeypatch.setattr(database, "SessionLocal", session_factory)
    asyncio.run(run_due_pass())


class TestFireDue:
    def test_a_due_routine_actually_fires(self, client, workspace, db, monkeypatch, observed_appends):
        """Smoke: Routines.claim_due, ScheduledWorkspace.stage and Routines.stamp_fire commit the actual room append on SQLite."""
        from tests.conftest import TestingSessionLocal

        routine_id = _due_routine(db, workspace)
        _run_fire_due(monkeypatch, TestingSessionLocal)

        db.expire_all()
        routine = db.execute(
            select(RoutineRecord).where(RoutineRecord.id == routine_id)
        ).scalar_one()
        assert routine.last_fired_at is not None, "routine never fired"
        assert routine.next_fires_at > datetime.now(timezone.utc), "schedule was not advanced"

        fired = db.execute(
            select(EventRecord).where(EventRecord.source == "system:routine")
        ).scalars().all()
        assert observed_appends == [row.id for row in fired]
        assert len(observed_appends) == 1

    def test_a_due_timer_actually_fires(self, client, workspace, db, monkeypatch, observed_appends):
        """Smoke: Timers.due, Timers.set_status and ScheduledWorkspace.stage commit the actual room append on SQLite."""
        from tests.conftest import TestingSessionLocal

        timer = TimerRecord(
            id=str(uuid.uuid4()), workspace_id=workspace["id"],
            channel_name=workspace["channel"]["name"], created_by="openagents:agent-alpha",
            message="wake up", delay_seconds=60,
            fires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            status="active",
        )
        db.add(timer)
        db.commit()

        _run_fire_due(monkeypatch, TestingSessionLocal)

        db.expire_all()
        refreshed = db.execute(
            select(TimerRecord).where(TimerRecord.id == timer.id)
        ).scalar_one()
        assert refreshed.status == "fired"
        fired = db.scalars(select(EventRecord).where(EventRecord.source == "system:timer")).all()
        assert observed_appends == [row.id for row in fired]
        assert len(observed_appends) == 1
