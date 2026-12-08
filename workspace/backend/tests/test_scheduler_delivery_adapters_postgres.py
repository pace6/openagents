"""Persisted scheduler room, delivery, and reader behaviour at the adapters."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.boundary import conversations
from app.business.scheduling import TimerPost
from app.infrastructure.postgres.room_messages import open_room_post_scope
from app.infrastructure.postgres.routines import open_routine_scope
from app.infrastructure.postgres.scheduled_messages import PostgresScheduledMessages
from app.infrastructure.postgres.watches import PostgresWatchAccess, open_watch_scope
from app.models import Channel, ChannelHumanMember, ChannelMember, EventRecord, WorkspaceMember
from app.services import agent_stream
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import delivery  # noqa: F401
from tests.test_scheduler_adapters import networks  # noqa: F401


def test_watch_access_readers_observes_the_new_private_room_participant(db, networks):
    """WatchAccess.readers observes the current audience after a participant joins."""
    here, _ = networks
    room = Channel(workspace_id=here, name="origin", title="Origin", visibility="private", owner_email="owner@example.test")
    db.add(room)
    db.commit()

    access = PostgresWatchAccess()
    with open_watch_scope(db):
        initial = access.readers(here, "origin")
        assert initial.owner == "owner@example.test" and not initial.people
        with Session(db.get_bind()) as writer:
            writer.add(ChannelHumanMember(channel_id=room.id, user_email="new-reader@example.test"))
            writer.commit()
        assert access.readers(here, "origin").people == frozenset({"new-reader@example.test"})


@pytest.mark.asyncio
async def test_timer_stage_saves_a_targeted_wake_without_hosted_delivery(db, networks, delivery):
    """ScheduledWorkspace.stage saves the Timer message and publishes the committed inbox wake."""
    here, _ = networks
    room = Channel(workspace_id=here, name="origin", title="Origin", visibility="public")
    db.add_all([room, WorkspaceMember(workspace_id=here, agent_name="agent-alpha", agent_type="claude")])
    db.flush()
    db.add(ChannelMember(channel_id=room.id, agent_name="agent-alpha"))
    db.commit()
    delivery.events.clear()

    rooms, _, _, schedule = conversations._staging
    with open_routine_scope(db, here):
        workspace = PostgresScheduledMessages(rooms, open_room_post_scope, schedule).workspace(here)
        content = "\u23f0 Timer fired (set by @agent-alpha): Inspect the queue"
        await workspace.stage(TimerPost(here, "origin", "agent-alpha", content))
        db.commit()

    with Session(db.get_bind()) as reader:
        timer, = reader.scalars(select(EventRecord).where(EventRecord.network_id == here))
        assert timer.payload["content"] == content
        assert timer.metadata_["target_agents"] == ["agent-alpha"]
    assert any(scope == agent_stream.wake_channel(here) and "system:timer" in data.get("m", [])
               for scope, data in delivery.events)
    assert not delivery.invocations and not delivery.pushes
