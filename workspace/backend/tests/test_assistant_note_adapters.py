"""Storage adapter coverage for assistant-note reads."""

from sqlalchemy.orm import Session

from app.business.access import Principal
from app.business.conversations import AssistantHistory
from app.business.direct_messages import dm_session_id
from app.infrastructure.postgres.agent_lifecycle import PostgresAgentLifecycle
from app.infrastructure.postgres.conversations import PostgresAssistantNotes, open_read_scope
from app.models import Channel, ChannelMember, EventRecord
from app.services import virtual_rooms
from tests.test_assistant_notes import RedisRecords
from tests.test_scheduler_adapters import networks  # noqa: F401


def test_assistant_note_read_uses_the_saved_redis_attempt_in_a_fresh_session(db, networks, monkeypatch):
    """AssistantNotes.read opens the private note from persisted Redis and SQL state."""
    workspace, _ = networks
    clock = [1_790_000_000_000]
    original = RedisRecords(clock)
    monkeypatch.setattr(virtual_rooms, "now_ms", lambda: clock[0])
    monkeypatch.setattr(virtual_rooms, "_redis", lambda: original)
    channel = Channel(workspace_id=workspace, name="pace6-room", visibility="public", status="active")
    db.add(channel)
    db.flush()
    db.add(ChannelMember(channel_id=channel.id, agent_name="connector"))
    attempt = virtual_rooms.VirtualRoom(
        name=virtual_rooms.new_name("source", "connector"), source=channel.name, anchor="source",
        owner="owner@demo.test", bot="connector", note="note", created=clock[0],
    )
    assert virtual_rooms.save(workspace, attempt, create=True)
    db.add_all([
        EventRecord(id=attempt.anchor, network_id=workspace, type="workspace.message.posted",
                    source="human:other@demo.test", target=f"channel/{channel.name}",
                    timestamp=clock[0] - 1, visibility="channel", payload={"content": "Context"},
                    metadata_={"assistant_agents": {"connector": {"delivered": False}}}),
        EventRecord(id=attempt.note, network_id=workspace, type="workspace.message.posted",
                    source="human:owner@demo.test", target=attempt.target, timestamp=clock[0],
                    visibility="channel", payload={"content": "Edited note"},
                    metadata_={"target_agents": ["connector"]}),
    ])
    db.commit()
    replacement = RedisRecords(clock)
    replacement.records = original.records.copy()
    monkeypatch.setattr(virtual_rooms, "_redis", lambda: replacement)

    viewer = Principal("agent", agent_name="connector")
    with Session(db.get_bind()) as fresh, open_read_scope(fresh, workspace, viewer=viewer):
        page = PostgresAssistantNotes(None).read(AssistantHistory(attempt.name, 19, 10))

    assert page.private_note.payload["content"] == "Edited note"



def test_busy_assistant_room_resolves_to_the_owner_dm_until_it_expires(monkeypatch):
    """Workspaces.resolve_busy_room reports the note's DM while its Redis attempt is live."""
    clock = [1_790_000_000_000]
    redis = RedisRecords(clock)
    monkeypatch.setattr(virtual_rooms, "now_ms", lambda: clock[0])
    monkeypatch.setattr(virtual_rooms, "_redis", lambda: redis)
    note = virtual_rooms.VirtualRoom(
        name=virtual_rooms.new_name("source", "connector"), source="pace6-room", anchor="source",
        owner="owner@demo.test", bot="connector", note="note", created=clock[0], touched=clock[0],
    )
    assert virtual_rooms.save("workspace", note, create=True)
    lifecycle = PostgresAgentLifecycle()

    with open_read_scope(None, "workspace"):
        assert lifecycle.resolve_busy_room(note.name, note.bot) == dm_session_id(
            "human:owner@demo.test", "openagents:connector",
        )
        clock[0] += virtual_rooms.IDLE_MS + 1
        assert lifecycle.resolve_busy_room(note.name, note.bot) is None
