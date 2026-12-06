import pytest
from types import SimpleNamespace
from sqlalchemy import select

from app.business.agent_lifecycle import AgentLifecycleKind
from app.models import EventRecord, WorkspaceMember


def test_agent_heartbeat_writes_through_the_shared_postgres_unit_of_work(db, workspace):
    from app.business.agent_lifecycle import AgentLifecycle, AgentLifecycleEvent
    from app.database import SessionLocal
    from app.infrastructure.postgres.agent_lifecycle import PostgresAgentLifecycle
    from app.infrastructure.postgres.conversations import PostgresUnitOfWork, open_read_scope
    from app.infrastructure.postgres.rooms import PostgresRooms

    network, agent = workspace["id"], "agent-alpha"
    adapter = PostgresAgentLifecycle()
    operation = AgentLifecycle(PostgresUnitOfWork(lambda _: None), adapter, PostgresRooms())
    with open_read_scope(db, network):
        change = AgentLifecycleEvent("heartbeat", network, AgentLifecycleKind.PING, f"openagents:{agent}", "core",
                                     1, {"agent_name": agent, "presence_state": "working"}, {}, "channel")
        operation.record_agent_presence(change, rollback_revoked=False)
    with SessionLocal() as reader:
        member = reader.get(WorkspaceMember, (network, agent))
        assert member.presence_state == "working"
        assert member.last_heartbeat is not None
        assert reader.get(EventRecord, change.id) is None


@pytest.mark.parametrize(("route", "kind", "status", "persisted"), [
    ("leave", "network.agent.leave", "offline", True),
    ("remove", "network.agent.remove", "removed", True),
    ("heartbeat", "network.ping", "online", False),
])
def test_unknown_member_keeps_dedicated_and_raw_receipts(client, db, workspace, route, kind, status, persisted):
    network, name = workspace["id"], "unregistered-agent"
    headers = {"X-Workspace-Token": workspace["token"]}
    response = client.post(f"/v1/{route}", headers=headers, json={"network": network, "agent_name": name})
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"agent_name": name, "status": status}

    raw = client.post("/v1/events", headers=headers, json={
        "network": network, "type": kind, "source": f"openagents:{name}", "target": "core",
        "payload": {"agent_name": name}, "metadata": {"marker": "raw"},
    })
    assert raw.status_code == 200, raw.text
    receipt = raw.json()["data"]
    assert receipt == {
        "id": receipt["id"], "type": kind, "source": f"openagents:{name}", "target": "core",
        "payload": {"agent_name": name}, "metadata": {"marker": "raw"}, "timestamp": receipt["timestamp"],
    }
    rows = db.scalars(select(EventRecord).where(EventRecord.network_id == network, EventRecord.type == kind)).all()
    assert len(rows) == (2 if persisted else 0)
    if persisted:
        row = next(row for row in rows if row.id == receipt["id"])
        assert (row.target, row.visibility, row.timestamp) == ("core", "channel", receipt["timestamp"])
    assert db.get(WorkspaceMember, (network, name)) is None


def test_raw_join_without_a_name_still_saves_and_publishes_after_commit(client, db, workspace, monkeypatch):
    from app.database import SessionLocal

    published = []

    def publish(workspace_id, event):
        with SessionLocal() as reader:
            saved = reader.get(EventRecord, event["id"])
            published.append((workspace_id, event, saved is not None))

    monkeypatch.setattr("app.routers.events.publish_event_snapshot", publish)
    response = client.post("/v1/events", headers={"X-Workspace-Token": workspace["token"]}, json={
        "network": workspace["id"], "type": "network.agent.join",
        "source": "openagents:legacy", "target": "core", "payload": {"opaque": True},
    })
    assert response.status_code == 200, response.text
    receipt = response.json()["data"]
    assert receipt["metadata"] == {}
    assert db.get(WorkspaceMember, (workspace["id"], "legacy")) is None
    assert published == [(workspace["id"], {**receipt, "visibility": "channel"}, True)]


def test_raw_session_revoked_metadata_rolls_back_a_lifecycle_write(client, db, workspace, monkeypatch):
    published = []
    monkeypatch.setattr("app.routers.events.publish_event_snapshot", lambda *args: published.append(args))
    response = client.post("/v1/events", headers={"X-Workspace-Token": workspace["token"]}, json={
        "network": workspace["id"], "type": "network.agent.join", "source": "openagents:rejected",
        "target": "core", "payload": {"agent_name": "rejected"}, "metadata": {"session_error": "session_revoked"},
    })
    assert response.status_code == 401, response.text
    assert "session_revoked" in response.json()["message"]
    assert db.get(WorkspaceMember, (workspace["id"], "rejected")) is None
    assert db.scalar(select(EventRecord).where(EventRecord.source == "openagents:rejected")) is None
    assert published == []


@pytest.mark.parametrize("raw", [True, False])
def test_join_entries_call_the_workspace_port_with_their_receipt_policy(client, workspace, monkeypatch, raw):
    calls = []

    def connect(event, token, *, rollback_revoked):
        calls.append((event, token, rollback_revoked))
        event.metadata.update(role="observer", session_id="port-session")
        return event

    monkeypatch.setattr("app.boundary.agent_lifecycle._lifecycle", SimpleNamespace(connect_agent=connect))
    network, token, name = workspace["id"], workspace["token"], "new-runtime"
    if raw:
        response = client.post("/v1/events", headers={"X-Workspace-Token": token}, json={
            "network": network, "type": "network.agent.join", "source": f"openagents:{name}",
            "target": "core", "payload": {"agent_name": name},
        })
        assert response.json()["data"]["metadata"] == {"role": "observer", "session_id": "port-session"}
    else:
        response = client.post("/v1/join", json={"network": network, "token": token, "agent_name": name})
        assert response.json()["data"]["role"] == "observer"
        assert response.json()["data"]["session_id"] == "port-session"
    assert response.status_code == 200, response.text
    [(joined, supplied_token, rollback_revoked)] = calls
    assert (joined.type, joined.target, joined.source, joined.network_id) == (
        AgentLifecycleKind.JOIN, "core", f"openagents:{name}", network,
    )
    assert (supplied_token, rollback_revoked) == (token, raw)


@pytest.mark.parametrize("entry", ["heartbeat", "raw_ping", "raw_rejected_ping", "hosted"])
def test_lifecycle_noop_keeps_the_boundary_identity_transaction(client, db, workspace, monkeypatch, entry):
    from app import access
    from app.database import SessionLocal
    from app.models import HostedAgent, User, Workspace, WorkspaceMembership
    from app.services import hosted_agents

    network = workspace["id"]
    name = "unregistered-agent"
    email = "first-login@example.test"
    db.get(Workspace, network).creator_email = email
    if entry == "hosted":
        db.add(HostedAgent(id="still-in-request", workspace_id=network, agent_name=name,
                           display_name="Disconnected runtime", owner_email=email, status="active"))
        # The runtime was found at entry, but is gone by the operation's lookup.
        monkeypatch.setattr(hosted_agents, "release", lambda *_: None)
    db.commit()

    roles = access.resolve_user_role
    monkeypatch.setattr(access, "verify_identity_claims", lambda bearer: {"email": email} if bearer == "first-login" else None)

    def resolve_role_with_first_login(session, workspace, bearer):
        # Stage Boundary's identity writes in the request's session and leave
        # the operation and its unit of work real.
        user = access.resolve_current_user(session, bearer)
        assert user is not None and user.email == email
        access.reconcile_memberships(session, user)
        return roles(session, workspace, bearer)

    monkeypatch.setattr(access, "resolve_user_role", resolve_role_with_first_login)
    scheduled = []
    monkeypatch.setattr(hosted_agents, "schedule_termination", scheduled.append)
    headers = {"Authorization": "Bearer first-login"}
    if entry == "heartbeat":
        response = client.post("/v1/heartbeat", json={"network": network, "agent_name": name}, headers=headers)
        expected = {"agent_name": name, "status": "online"}
    elif entry == "hosted":
        response = client.delete(f"/v1/hosted-agents/{name}?network={network}", headers=headers)
        expected = {"agentName": name, "status": "removed"}
    else:
        metadata = {"session_error": "session_revoked"} if entry == "raw_rejected_ping" else {}
        response = client.post("/v1/events", json={
            "network": network, "type": "network.ping", "source": f"openagents:{name}",
            "target": "core", "payload": {"agent_name": name}, "metadata": metadata,
        }, headers=headers)
        assert response.status_code == (401 if metadata else 200), response.text
        if not metadata:
            assert response.json()["data"]["metadata"] == {}
        expected = None
    if expected is not None:
        assert response.status_code == 200, response.text
        assert response.json()["data"] == expected

    with SessionLocal() as reader:
        user = reader.scalar(select(User).where(User.email == email))
        if entry == "raw_rejected_ping":
            assert user is None
        else:
            assert user is not None
            assert reader.get(WorkspaceMembership, (network, user.id)).role == "owner"
        assert reader.get(WorkspaceMember, (network, name)) is None
        assert reader.scalar(select(EventRecord).where(
            EventRecord.network_id == network, EventRecord.type == "network.ping",
        )) is None
    assert scheduled == (["still-in-request"] if entry == "hosted" else [])


@pytest.mark.parametrize(("claim", "expected_status"), [("malformed", 401), ("ordinary", 200), ("migrated", 200)])
def test_raw_shared_credential_join_uses_only_a_migrated_connection(client, db, workspace, claim, expected_status):
    from app.models import Node

    network = workspace["id"]
    node_id = "ff0bcaee-3413-460c-b70f-6d133007a80b"
    db.add(Node(id=node_id, workspace_id=network, node_key="connector", owner_email="legacy-owner@example.test",
                legacy_workspace_token=claim == "migrated"))
    db.commit()

    response = client.post("/v1/events", headers={"X-Workspace-Token": workspace["token"]}, json={
        "network": network, "type": "network.agent.join", "source": "openagents:legacy",
        "target": "core", "payload": {"agent_name": "legacy", "node_id": "bad-id" if claim == "malformed" else node_id.upper()},
    })
    assert response.status_code == expected_status, response.text
    joined = db.get(WorkspaceMember, (network, "legacy"))
    if claim == "malformed":
        assert response.json()["message"] == "invalid_connection"
        assert joined is None
    else:
        assert joined is not None
        assert joined.node_id == (node_id if claim == "migrated" else None)
        if claim == "migrated":
            assert joined.owner_email == "legacy-owner@example.test"
