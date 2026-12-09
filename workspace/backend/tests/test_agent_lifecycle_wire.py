from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business.agent_lifecycle import AgentLifecycleKind
from app.models import EventRecord, WorkspaceMember


def test_save_agent_presence_persists_the_heartbeat(db, workspace):
    """Workspaces.save_agent_presence flushes the supplied presence into the caller's transaction."""
    from app.infrastructure.postgres.agent_lifecycle import PostgresAgentLifecycle
    from app.infrastructure.postgres.conversations import open_read_scope

    network, agent = workspace["id"], "agent-alpha"
    engine = db.get_bind()
    with engine.begin() as connection, Session(bind=connection) as writer, open_read_scope(writer, network):
        member = writer.get(WorkspaceMember, (network, agent))
        member.presence_state = "working"
        member.last_heartbeat = datetime.now(timezone.utc)
        PostgresAgentLifecycle().save_agent_presence(member)

    with Session(engine) as reader:
        saved = reader.get(WorkspaceMember, (network, agent))
        assert saved.presence_state == "working"
        assert saved.last_heartbeat is not None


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


@pytest.mark.parametrize("entry", ["raw", "dedicated", "raw-nameless", "raw-ping", "raw-revoked-ping"])
def test_lifecycle_entries_call_the_workspace_port_with_their_receipt_policy(client, db, workspace, monkeypatch, entry):
    from app.business.agent_lifecycle import AgentLifecycleRejected
    from app.config import config
    from app.database import get_db
    from app.firebase_auth import mint_workspace_session
    from app.models import User

    calls = []
    publications = []
    order = []
    raw = entry != "dedicated"
    nameless = entry == "raw-nameless"
    ping = entry in ("raw-ping", "raw-revoked-ping")
    revoked = entry == "raw-revoked-ping"
    kind = AgentLifecycleKind.PING if ping else AgentLifecycleKind.JOIN
    network, token = workspace["id"], workspace["token"]
    name = "unregistered-agent" if ping else "legacy" if nameless else "new-runtime"
    source = "human:user" if ping else f"openagents:{name}"
    headers = {"X-Workspace-Token": token}
    if ping:
        db.add(User(email="test@example.com", last_login_at=datetime(2020, 1, 1, tzinfo=timezone.utc)))
        db.commit()
        monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "isolated-ping-test-session-secret-with-sufficient-length")
        bearer, _ = mint_workspace_session({
            "email": "test@example.com", "firebase_uid": "signed-in-ping-caller", "display_name": "Ping Caller",
        })
        headers = {"Authorization": f"Bearer {bearer}"}
        commit = db.commit

        def commit_request():
            commit()
            order.append("commit")

        monkeypatch.setattr(db, "commit", commit_request)
        monkeypatch.setitem(client.app.dependency_overrides, get_db, lambda: db)

    def connect(event, token, *, rollback_revoked):
        calls.append((event, token, rollback_revoked))
        if not nameless:
            event.metadata.update(role="observer", session_id="port-session")
        return event

    def record_presence(event, *, rollback_revoked):
        calls.append((event, None, rollback_revoked))
        order.append("presence")
        if event.metadata.get("session_error") == "session_revoked" and rollback_revoked:
            db.rollback()
            raise AgentLifecycleRejected("session_revoked")
        return event

    def publish(network, snapshot):
        assert len(calls) == 1
        publications.append((network, snapshot))
        order.append("publish")

    monkeypatch.setattr("app.boundary.agent_lifecycle._lifecycle", SimpleNamespace(
        connect_agent=connect, record_agent_presence=record_presence,
    ))
    monkeypatch.setattr("app.routers.events.publish_event_snapshot", publish)
    if raw:
        payload = {"opaque": True} if nameless else {"agent_name": name}
        metadata = {"session_error": "session_revoked"} if revoked else {}
        response = client.post("/v1/events", headers=headers, json={
            "network": network, "type": kind.value, "source": source, "target": "core", "payload": payload,
            **({"visibility": "direct", "metadata": metadata} if ping else {}),
        })
    else:
        response = client.post("/v1/join", json={"network": network, "token": token, "agent_name": name})

    assert response.status_code == (401 if revoked else 200), response.text
    [(called, supplied_token, rollback_revoked)] = calls
    expected_source = "human:test@example.com" if ping else source
    assert (called.type, called.target, called.source, called.network_id) == (kind, "core", expected_source, network)
    assert (supplied_token, rollback_revoked) == (None if ping else token, raw)
    if revoked:
        assert "session_revoked" in response.json()["message"]
        assert order == ["presence"]
        assert publications == []
    elif raw:
        receipt = response.json()["data"]
        assert receipt["metadata"] == ({} if nameless or ping else {"role": "observer", "session_id": "port-session"})
        if nameless or ping:
            assert called.payload == (payload if nameless else {
                **payload, "sender_email": "test@example.com", "sender_id": "test@example.com",
            })
            assert publications == [(network, {**receipt, "visibility": "direct" if ping else "channel"})]
        if ping:
            assert order == ["presence", "commit", "publish"]
    else:
        assert response.json()["data"]["role"] == "observer"
        assert response.json()["data"]["session_id"] == "port-session"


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
