from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Channel, EventRecord, HostedAgent, Node, Workspace, WorkspaceMember


@pytest.mark.parametrize("entry", ["dedicated", "raw", "hosted"])
def test_master_removal_with_multiple_successors_returns_500_and_rolls_back(
        postgres_scratch, integration_app, monkeypatch, entry):
    engine, _ = postgres_scratch
    network = str(uuid4())
    token = f"test-{network}"
    node_id = str(uuid4())
    hosted_id = f"hosted-{network}"
    with Session(engine) as db:
        db.add(Workspace(id=network, name="Master removal", password_hash=token))
        db.flush()
        db.add(Node(id=node_id, workspace_id=network, node_key=f"node-{network}",
                    owner_email="hosted-owner@example.test", legacy_workspace_token=True))
        db.flush()
        db.add_all([
            WorkspaceMember(workspace_id=network, agent_name="old", role="master", node_id=node_id),
            WorkspaceMember(workspace_id=network, agent_name="next-a", role="member"),
            WorkspaceMember(workspace_id=network, agent_name="next-b", role="member"),
            Channel(workspace_id=network, name="team", master_agent="old"),
            HostedAgent(id=hosted_id, workspace_id=network, agent_name="old", display_name="Hosted master",
                        node_id=node_id, owner_email="hosted-owner@example.test", status="active"),
        ])
        db.commit()

    def request_db():
        with Session(engine, autoflush=False) as db:
            yield db

    scheduled = []
    monkeypatch.setitem(integration_app.dependency_overrides, get_db, request_db)
    monkeypatch.setattr("app.services.hosted_agents.schedule_termination", scheduled.append)
    headers = {"X-Workspace-Token": token}

    def remove(client):
        if entry == "dedicated":
            return client.post("/v1/remove", json={"network": network, "agent_name": "old"}, headers=headers)
        if entry == "raw":
            return client.post("/v1/events", json={
                "network": network, "type": "network.agent.remove", "source": "human:user",
                "target": "core", "payload": {"agent_name": "old"},
            }, headers=headers)
        return client.delete(f"/v1/hosted-agents/old?network={network}", headers=headers)

    http = TestClient(integration_app, raise_server_exceptions=False)
    try:
        response = remove(http)
        assert (response.status_code, response.text) == (500, "Internal Server Error")
    finally:
        http.close()

    with Session(engine) as db:
        old = db.get(WorkspaceMember, (network, "old"))
        assert (old.role, old.status, old.node_id) == ("master", "offline", node_id)
        assert db.scalar(select(Channel.master_agent).where(Channel.workspace_id == network)) == "old"
        assert db.scalar(select(EventRecord.id).where(EventRecord.network_id == network)) is None
        assert db.get(Node, node_id) is not None
        hosted = db.get(HostedAgent, hosted_id)
        assert (hosted.status, hosted.node_id) == ("active", node_id)
    assert scheduled == []
