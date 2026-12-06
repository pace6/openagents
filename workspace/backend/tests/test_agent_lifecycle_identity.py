"""HTTP characterization of the identity writes made before a raw ping."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.config import config
from app.database import SessionLocal
from app.firebase_auth import mint_workspace_session
from app.models import Channel, EventRecord, User, Workspace, WorkspaceMember


@pytest.mark.parametrize(("route", "returning", "rejected"), [
    pytest.param("room", False, False, id="room-first-login"),
    pytest.param("room", True, False, id="room-returning"),
    pytest.param("direct", False, False, id="direct-first-login"),
    pytest.param("direct", True, False, id="direct-returning"),
    pytest.param("direct", True, True, id="direct-rejected-returning"),
])
def test_raw_noop_ping_preserves_the_v68_identity_transaction(client, db, workspace, monkeypatch, route, returning, rejected):
    network = workspace["id"]
    email = "ping-caller@example.test"
    old_login = datetime(2020, 1, 1, tzinfo=timezone.utc)
    name = "unregistered-agent"
    db.get(Workspace, network).creator_email = email
    db.add(Channel(workspace_id=network, name="ping-room", visibility="public"))
    if returning:
        db.add(User(email=email, last_login_at=old_login))
    db.commit()

    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "isolated-ping-test-session-secret-with-sufficient-length")
    bearer, _ = mint_workspace_session({
        "email": email, "firebase_uid": "signed-in-ping-caller", "display_name": "Ping Caller",
    })
    target = "channel/ping-room" if route == "room" else "core"
    visibility = "channel" if route == "room" else "direct"
    started_at = datetime.now(timezone.utc)
    response = client.post("/v1/events", headers={"Authorization": f"Bearer {bearer}"}, json={
        "network": network, "type": "network.ping", "source": "human:user", "target": target,
        "visibility": visibility, "payload": {"agent_name": name},
        "metadata": {"session_error": "session_revoked"} if rejected else {},
    })
    assert response.status_code == (401 if rejected else 200), response.text
    if rejected:
        assert "session_revoked" in response.json()["message"]
    else:
        assert response.json()["data"]["target"] == target

    with SessionLocal() as reader:
        user = reader.scalar(select(User).where(User.email == email))
        assert user is not None
        if rejected:
            assert user.last_login_at.replace(tzinfo=timezone.utc) == old_login
            assert user.firebase_uid is None and user.display_name is None
        else:
            assert user.last_login_at.replace(tzinfo=timezone.utc) >= started_at
            assert (user.firebase_uid, user.display_name) == ("signed-in-ping-caller", "Ping Caller")
        assert reader.get(WorkspaceMember, (network, name)) is None
        assert reader.scalar(select(EventRecord.id).where(
            EventRecord.network_id == network, EventRecord.type == "network.ping",
        )) is None
