"""PostgreSQL coverage for the stored results of Watch operations."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.business.watches import Wake
from app.infrastructure.postgres.watches import PostgresWatchMessages, PostgresWatches, open_watch_scope
from app.models import AgentWatch, Workspace
from tests.fakes.scheduling import RecordingRoomMessageStaging
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_scheduler_adapters import networks, watch_row  # noqa: F401


NOW = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)


def test_record_fire_keeps_the_count_time_and_status(db, networks):
    """Watches.record_fire persists the supplied fire history on the selected Watch."""
    here, _ = networks
    db.add(watch_row(here, "watch", fires=1, max_fires=2))
    db.commit()

    with open_watch_scope(db):
        watches = PostgresWatches()
        watch = watches.get("watch")
        watches.record_fire([replace(watch, fires=2, status="exhausted", last_fired_at=NOW)])
        db.commit()

    with Session(db.get_bind()) as reader:
        saved = reader.get(AgentWatch, "watch")
        assert (saved.fires, saved.status, saved.last_fired_at) == (2, "exhausted", NOW)


def test_set_status_persists_expiry(db, networks):
    """Watches.set_status records the expiry of the selected Watch."""
    here, _ = networks
    db.add(watch_row(here, "watch", expires_at=NOW - timedelta(seconds=1)))
    db.commit()

    with open_watch_scope(db):
        PostgresWatches().set_status("watch", "expired")
        db.commit()

    with Session(db.get_bind()) as reader:
        assert reader.get(AgentWatch, "watch").status == "expired"


def test_expired_does_not_return_an_already_swept_watch(db, networks):
    """Watches.expired does not select a second wake after expiry is recorded."""
    here, _ = networks
    db.add(watch_row(here, "swept", status="expired", expires_at=NOW - timedelta(seconds=1)))
    db.commit()

    with open_watch_scope(db):
        assert PostgresWatches().expired(NOW, 50) == []


@pytest.mark.asyncio
async def test_watch_message_stage_translates_the_wake_at_the_room_port(db, networks):
    """WatchMessages.stage passes the Watch wake and its routing fields to RoomMessageStaging."""
    here, _ = networks
    rooms = RecordingRoomMessageStaging()
    adapter = PostgresWatchMessages(rooms, lambda *args, **kwargs: nullcontext(), None)
    watch = {"kind": "completed", "subject_thread": "work"}
    with open_watch_scope(db) as scope:
        scope.workspaces[here] = db.get(Workspace, here)
        saved = await adapter.stage(Wake(here, "yumi", "origin", "Report is ready.", watch, 1, None))

    message, = rooms.messages
    assert (message.source, message.target) == ("system:watch", "channel/origin")
    assert message.payload == {"content": "Report is ready.", "message_type": "chat"}
    assert message.metadata == {"watch": watch, "target_agents": ["yumi"], "cloud_agent_depth": 1}
    assert saved.id == message.id
