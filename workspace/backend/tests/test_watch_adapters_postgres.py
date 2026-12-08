"""PostgreSQL coverage for the stored results of Watch operations."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.boundary import conversations
from app.business.watches import Wake
from app.infrastructure.postgres.room_messages import open_room_post_scope
from app.infrastructure.postgres.watches import PostgresWatchMessages, PostgresWatches, open_watch_scope
from app.models import AgentWatch, Channel, ChannelMember, EventRecord, Workspace, WorkspaceMember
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
async def test_stage_persists_the_wake_in_the_origin(db, networks):
    """WatchMessages.stage writes the Watch message and routing fields to the origin."""
    here, _ = networks
    room = Channel(workspace_id=here, name="origin", title="Feishu: Li Lei", visibility="public")
    db.add_all([WorkspaceMember(workspace_id=here, agent_name="yumi", agent_type="claude"), room])
    db.flush()
    db.add(ChannelMember(channel_id=room.id, agent_name="yumi"))
    db.commit()

    rooms, _, _, schedule = conversations._staging
    adapter = PostgresWatchMessages(rooms, open_room_post_scope, schedule)
    with open_watch_scope(db) as scope:
        scope.workspaces[here] = db.get(Workspace, here)
        saved = await adapter.stage(Wake(here, "yumi", "origin", "Report is ready.",
                                         {"kind": "completed", "subject_thread": "work"}, 1, None))
        db.commit()

    with Session(db.get_bind()) as reader:
        post = reader.get(EventRecord, saved.id)
        assert (post.source, post.target) == ("system:watch", "channel/origin")
        assert post.metadata_["watch"] == {"kind": "completed", "subject_thread": "work"}
        assert post.metadata_["target_agents"] == ["yumi"]
        assert post.metadata_["cloud_agent_depth"] == 1


def test_save_keeps_the_granted_agents_name_as_the_watch_subject(db, networks):
    """Watches.save persists an agent enrollment's subject."""
    from app.business.watches import WatchEnrollment, WatchSubject

    here, _ = networks
    enrollment = WatchEnrollment(here, "watcher", "origin", WatchSubject("agent", "private-agent"),
                                 "Tell me", NOW + timedelta(minutes=30), 10)
    with open_watch_scope(db):
        watch_id = PostgresWatches().save(enrollment, fires=0)
        db.commit()

    with Session(db.get_bind()) as reader:
        assert reader.get(AgentWatch, watch_id).subject == "private-agent"
