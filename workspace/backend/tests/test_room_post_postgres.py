"""Room-state locking must let a concurrent membership insert finish."""

from uuid import uuid4

from sqlalchemy import select


from app.models import Channel, ChannelMember, EventRecord, Workspace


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
