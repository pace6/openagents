# -*- coding: utf-8 -*-
"""The timer firing happy path uses an aware clock and stored times."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import EventRecord, TimerRecord
from app.services import agent_stream
from tests.scheduler_helpers import delivery  # noqa: F401


def _run_fire_due(monkeypatch, session_factory):
    """Run the scheduler's firing pass against the test database."""
    import app.database as database
    from app.boundary.jobs import run_due_pass

    monkeypatch.setattr(database, "SessionLocal", session_factory)
    asyncio.run(run_due_pass())


class TestFireDue:
    def test_a_due_timer_actually_fires(self, workspace, db, monkeypatch, observed_appends, delivery):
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
        fired, = db.scalars(select(EventRecord).where(EventRecord.source == "system:timer"))
        assert observed_appends == [fired.id]
        assert fired.network_id == workspace["id"]
        assert fired.metadata_["target_agents"] == ["agent-alpha"]
        wake = agent_stream.wake_channel(workspace["id"])
        assert [data["m"] for channel, data in delivery.events if channel == wake] == [["system:timer"]]
        assert not delivery.invocations and not delivery.pushes
