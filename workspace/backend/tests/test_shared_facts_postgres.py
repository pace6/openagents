"""PostgreSQL lock contracts of the shared fact reads."""

import pytest
from sqlalchemy import event, update

from app.business.access import Principal
from app.business.room_names import ASSISTANT_ROOM_PREFIX
from app.infrastructure.postgres.conversations import PostgresMessages, PostgresUnitOfWork, open_read_scope
from app.infrastructure.postgres.rooms import PostgresRooms
from app.infrastructure.postgres.shared_facts import PostgresAgents
from app.models import Channel, EventRecord, WorkspaceMember
from tests.test_scheduler_adapters import networks  # noqa: F401


pytestmark = pytest.mark.postgres


@pytest.fixture
def statements(db):
    queries = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        yield queries
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)


def test_rooms_room_refreshes_a_locked_archived_room(db, networks, statements):
    """Rooms.room refreshes the loaded row with PostgreSQL's posting lock."""
    here, _ = networks
    row = Channel(workspace_id=here, name="work", status="active")
    db.add(row)
    db.flush()
    db.execute(update(Channel).where(Channel.id == row.id).values(status="archived"),
               execution_options={"synchronize_session": False})
    assert row.status == "active"

    with open_read_scope(db, here):
        room = PostgresRooms().room("work", lock=True)

    assert room.id == row.id and room.status == "archived"
    assert any("FROM channels" in query and query.rstrip().endswith("FOR NO KEY UPDATE") for query in statements)


def test_agents_agent_locks_a_removed_agent(db, networks, statements):
    """Agents.agent uses PostgreSQL FOR UPDATE on the chosen Workspace membership."""
    here, _ = networks
    db.add(WorkspaceMember(workspace_id=here, agent_name="helper", status="removed"))
    db.flush()

    with open_read_scope(db, here):
        agent = PostgresAgents().agent("helper", lock=True)

    assert agent.agent_name == "helper" and agent.status == "removed"
    assert any("FROM workspace_members" in query and query.rstrip().endswith("FOR UPDATE") for query in statements)


def test_messages_get_locks_an_event_without_viewer_filtering(db, networks, statements):
    """Messages.get uses PostgreSQL FOR UPDATE, with physical event scope rather than viewer scope."""
    here, _ = networks
    db.add(Channel(workspace_id=here, name="locked-room", owner_email="owner@example.test", visibility="private"))
    db.add(EventRecord(id="room-edit", network_id=here, type="workspace.message.edited",
                       source="human:owner@example.test", target="channel/locked-room", timestamp=1,
                       payload={"content": "edit"}, visibility="channel"))
    db.add(EventRecord(id="assistant-note", network_id=here, type="workspace.message.posted",
                       source="human:owner@example.test", target=f"channel/{ASSISTANT_ROOM_PREFIX}private", timestamp=2,
                       payload={"content": "@other@demo.test https://example.test/"}, visibility="channel"))
    db.flush()

    viewer = Principal("human", email="outsider@example.test", workspace_id=here)
    with open_read_scope(db, here, viewer=viewer):
        messages = PostgresMessages(PostgresUnitOfWork(lambda _: None))
        message = messages.get("room-edit", lock=True)
        assert messages.get("assistant-note") is None

    assert message.id == "room-edit" and message.type == "workspace.message.edited"
    assert any("FROM events" in query and query.rstrip().endswith("FOR UPDATE") for query in statements)
