"""Persisted scheduler room, delivery, and reader behaviour at the adapters."""

from contextlib import nullcontext

import pytest
from sqlalchemy.orm import Session

from app.business.scheduling import RoutinePost, TimerPost
from app.infrastructure.postgres.routines import open_routine_scope
from app.infrastructure.postgres.scheduled_messages import PostgresScheduledMessages
from app.infrastructure.postgres.watches import PostgresWatchAccess, open_watch_scope
from app.models import Channel, ChannelHumanMember, ChannelMember, CloudAgentConfig, WorkspaceMember
from tests.fakes.scheduling import RecordingRoomMessageStaging
from tests.test_scheduler_adapters import networks  # noqa: F401


def test_watch_access_readers_observes_the_new_private_room_participant(db, networks):
    """WatchAccess.readers observes the current audience after a participant joins;
    WatchAccess.acting_person names a personal Yumi room's owner, lower-cased."""
    here, _ = networks
    room = Channel(workspace_id=here, name="origin", title="Origin", visibility="private", owner_email="owner@example.test")
    personal = Channel(workspace_id=here, name="yumi-mia", title="Yumi", owner_email="Mia@Example.Test", status="active")
    db.add_all([room, personal, Channel(workspace_id=here, name="empty", title="Empty", visibility="private"),
                WorkspaceMember(workspace_id=here, agent_name="yumi", agent_type="cloud:openagents", status="online"),
                CloudAgentConfig(workspace_id=here, agent_name="yumi", provider="openagents", model="m", api_key="")])
    db.flush()
    db.add(ChannelMember(channel_id=personal.id, agent_name="yumi"))
    db.commit()

    access = PostgresWatchAccess()
    with open_watch_scope(db):
        assert access.acting_person(here, "yumi-mia") == "mia@example.test"
        initial = access.readers(here, "origin")
        assert initial.owner == "owner@example.test" and not initial.people
        empty = access.readers(here, "empty")
        assert not empty.people and empty.owner is None and not empty.personal
        with Session(db.get_bind()) as writer:
            writer.add(ChannelHumanMember(channel_id=room.id, user_email="new-reader@example.test"))
            writer.commit()
        assert access.readers(here, "origin").people == frozenset({"new-reader@example.test"})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["timer", "routine"])
async def test_scheduled_workspace_stage_translates_the_chat_at_the_room_port(db, networks, kind):
    """ScheduledWorkspace.stage passes the Timer or Routine chat to RoomMessageStaging."""
    here, _ = networks
    rooms = RecordingRoomMessageStaging()
    adapter = PostgresScheduledMessages(rooms, lambda *args, **kwargs: nullcontext(), None)
    if kind == "timer":
        chat = TimerPost(here, "origin", "agent-alpha", "Inspect the queue")
        expected = {"content": "Inspect the queue", "message_type": "chat"}
    else:
        chat = RoutinePost(here, "routines:agent-alpha", "agent-alpha", "Run", "routine", "origin")
        expected = {"content": "Run", "message_type": "chat", "routine_id": "routine",
                    "routine_agent": "agent-alpha", "source_channel": "origin"}

    with open_routine_scope(db, here):
        await adapter.workspace(here).stage(chat)

    message, = rooms.messages
    assert (message.source, message.target) == (f"system:{kind}", f"channel/{chat.room}")
    assert message.payload == expected
    assert message.metadata["target_agents"] == ["agent-alpha"]
