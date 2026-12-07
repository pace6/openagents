"""Room-state locking must let a concurrent membership insert finish."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from openagents.core.onm_events import Event
from openagents.core.onm_mods import PipelineContext

from app.boundary.conversations import post_room_event
from app.infrastructure.postgres.room_messages import PostgresRoomPosting
from app.models import Channel, ChannelMember, EventRecord, Workspace, WorkspaceMember


def test_postgres_room_post_allows_a_concurrent_join_of_its_target(postgres_scratch, monkeypatch):
    engine, _ = postgres_scratch
    sessions = sessionmaker(bind=engine, autoflush=False)
    workspace_id = str(uuid4())
    with sessions.begin() as db:
        db.add(Workspace(id=workspace_id, name="Room lock test", password_hash="test-token"))
        db.flush()
        db.add(WorkspaceMember(workspace_id=workspace_id, agent_name="worker", status="online"))
        room = Channel(workspace_id=workspace_id, name="test-room", status="active")
        db.add(room)
        db.flush()
        room_id = room.id

    lock_room = PostgresRoomPosting.lock_room
    stage = PostgresRoomPosting.stage
    joined = []

    def join_while_post_holds_the_room_lock(self, reply):
        state = lock_room(self, reply)
        with sessions() as other_writer:
            with pytest.raises(OperationalError) as locked:
                other_writer.scalar(select(Channel.id).where(Channel.id == room_id).with_for_update(
                    key_share=True, nowait=True,
                ))
            assert getattr(locked.value.orig, "sqlstate", None) == "55P03" or getattr(
                locked.value.orig, "pgcode", None,
            ) == "55P03"

        # This insert checks the FK on the room while the post still holds
        # its lock. The post has yet to stage its own join for this agent.
        with sessions.begin() as membership:
            membership.execute(text("SET LOCAL lock_timeout = '1s'"))
            membership.add(ChannelMember(channel_id=room_id, agent_name="worker"))
        joined.append("worker")
        return state

    def stage_the_join_plan(self, reply, changes):
        assert changes.agents_to_join == ("worker",)
        assert joined == ["worker"]
        stage(self, reply, changes)

    monkeypatch.setattr(PostgresRoomPosting, "lock_room", join_while_post_holds_the_room_lock)
    monkeypatch.setattr(PostgresRoomPosting, "stage", stage_the_join_plan)

    event = Event(type="workspace.message.posted", source="human:user", target="channel/test-room",
                  network=workspace_id, payload={"content": "@worker check this"})
    with sessions() as db:
        workspace = db.get(Workspace, workspace_id)
        context = PipelineContext(network_id=workspace_id, agent_address=event.source, db=db,
                                  workspace=workspace, token=workspace.password_hash)
        effects = []
        result = asyncio.run(post_room_event(event, context, schedule=effects.append))

    with sessions() as reader:
        assert reader.scalars(select(ChannelMember.agent_name).where(ChannelMember.channel_id == room_id)).all() == ["worker"]
        assert reader.get(EventRecord, result.message.id).metadata_["target_agents"] == ["worker"]


def test_room_master_removal_uses_postgres_name_order(postgres_scratch, integration_app, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session

    from app.database import get_db

    engine, _ = postgres_scratch
    network = str(uuid4())
    token = f"test-{network}"
    with Session(engine) as session:
        session.add(Workspace(id=network, name="Room removal", password_hash=token))
        session.commit()

    def request_db():
        with Session(engine, autoflush=False) as session:
            yield session

    monkeypatch.setitem(integration_app.dependency_overrides, get_db, request_db)
    client = TestClient(integration_app)
    try:
        response = client.post("/v1/events", headers={"X-Workspace-Token": token}, json={
            "network": network, "type": "network.channel.create", "source": "human:user", "target": "core",
            "payload": {"name": "room", "participants": ["zed", "middle", "alpha"], "master": "middle"},
        })
        assert response.status_code == 200, response.text
        room = response.json()["data"]["metadata"]["channel_id"]
        response = client.post("/v1/events", headers={"X-Workspace-Token": token}, json={
            "network": network, "type": "network.channel.leave", "source": "openagents:middle", "target": "core",
            "payload": {"channel": "room", "agent_name": "middle"},
        })
        assert response.status_code == 200, response.text
    finally:
        client.close()
    with Session(engine) as reader:
        assert reader.get(Channel, room).master_agent == "alpha"
        assert set(reader.scalars(select(ChannelMember.agent_name).where(ChannelMember.channel_id == room))) == {"alpha", "zed"}
        assert reader.get(EventRecord, response.json()["data"]["id"]).target == "core"
