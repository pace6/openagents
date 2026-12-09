"""PostgreSQL checks for the event store queries that exist only as PostgreSQL SQL."""

from uuid import uuid4

import pytest
from sqlalchemy.orm import sessionmaker

from app.models import EventRecord
from app.services.event_store import (
    EventStore, PollMatch, PollScope, PollWindow, Service, _workspace_types_matching,
)


@pytest.fixture
def db(postgres_scratch):
    engine, _ = postgres_scratch
    with sessionmaker(bind=engine, autoflush=False)() as session:
        yield session
        session.rollback()


def event(workspace_id, type, timestamp, **fields):
    return EventRecord(id=str(uuid4()), network_id=workspace_id, type=type, source="openagents:bot",
                       target="channel/general", timestamp=timestamp, payload={"content": "hi"}, **fields)


def test_types_matching_a_prefix_come_only_from_the_workspace(db):
    workspace, other = str(uuid4()), str(uuid4())
    db.add_all([
        event(workspace, "workspace.message.posted", 1),
        event(workspace, "workspace.messageX", 2),
        event(workspace, "workspace.agent.control", 3),
        event(other, "workspace.message.edited", 4),
    ])
    db.flush()

    assert _workspace_types_matching(db, workspace, "workspace.message") == [
        "workspace.message.posted", "workspace.messageX"]


def test_an_agents_inbox_poll_returns_only_the_post_addressed_to_it(db):
    workspace = str(uuid4())
    mine = event(workspace, "workspace.message.posted", 1, metadata_={"target_agents": ["helper"]})
    db.add_all([mine, event(workspace, "workspace.message.posted", 2, metadata_={"target_agents": ["other"]})])
    db.flush()

    page = EventStore(db, workspace, Service()).read_events(
        PollScope(target=None, channel="general", conversation=None, member=None),
        PollWindow(after=None, before=None, sort="asc", limit=10),
        PollMatch(event_type=None, search=None, exclude_message_types=None, agent="helper",
                  hidden_targets=set(), dm_addresses=None),
    )

    assert [row.id for row in page.rows] == [mine.id]
