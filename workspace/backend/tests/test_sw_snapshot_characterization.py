"""Conversation snapshot routes at the Sharing/Workspace P1 baseline."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import EventRecord, ShareSnapshot, Workspace
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401


def snapshot_room(db, workspace):
    row = db.get(Workspace, workspace["id"])
    row.require_login = False
    db.commit()
    return workspace["channel"]["name"]


def snapshot_event(workspace, channel, identifier, timestamp, source, content, message_type="chat"):
    return EventRecord(
        id=identifier, network_id=workspace["id"], type="workspace.message.posted", source=source,
        target=f"channel/{channel}", visibility="channel", timestamp=timestamp,
        created_at=datetime.fromtimestamp(timestamp / 1000, timezone.utc),
        payload={"content": content, "message_type": message_type},
    )


@pytest.mark.parametrize("shared_credential", [False, True], ids=["bearer", "bearer-and-token"])
def test_snapshot_routes_refuse_a_signed_workspace_session(client, db, workspace, sign_in, shared_credential):
    """characterization; split in P2–P4. All three routes refuse the signed bearer."""
    channel = snapshot_room(db, workspace)
    signed = sign_in(workspace, "snapshot-owner", "owner")
    assert client.get("/v1/account/workspaces", headers=signed).status_code == 200
    existing = ShareSnapshot(workspace_id=workspace["id"], channel_name=channel, title="Saved",
                             created_by="human:snapshot-owner", snapshot_data=[], share_token="existing-snapshot",
                             message_count=0)
    db.add(existing)
    db.flush()
    existing_id = existing.id
    db.commit()
    headers = {**machine(workspace), **signed} if shared_credential else signed
    query = {"network": workspace["id"]}

    responses = (
        client.post("/v1/shares", headers=headers, json={**query, "channel": channel}),
        client.get("/v1/shares", headers=headers, params=query),
        client.delete(f"/v1/shares/{existing_id}", headers=headers, params=query),
    )
    for response in responses:
        assert response.status_code == 401
        assert response.json() == {"code": 401, "message": "Unauthorized", "data": None}
    with Session(db.get_bind()) as reader:
        rows = reader.execute(select(ShareSnapshot.id, ShareSnapshot.status)
                              .where(ShareSnapshot.workspace_id == workspace["id"])).all()
        assert rows == [(existing_id, "active")]


def test_legacy_snapshot_is_a_stored_chat_copy_and_can_be_revoked(client, db, workspace):
    """characterization; split in P2–P4. The token route publishes a stable copy of chat only."""
    channel = snapshot_room(db, workspace)
    db.add_all([
        snapshot_event(workspace, channel, "later", 3000, "openagents:agent-alpha", "Second chat"),
        snapshot_event(workspace, channel, "status", 2000, "openagents:agent-alpha", "Internal status", "status"),
        snapshot_event(workspace, channel, "earlier", 1000, "human:Ann", "First chat"),
    ])
    db.commit()
    headers = machine(workspace)
    query = {"network": workspace["id"]}
    snapshot = saved(client.post("/v1/shares", headers=headers, json={**query, "channel": channel}))
    assert snapshot["message_count"] == 2
    assert saved(client.get("/v1/shares", headers=headers, params=query)) == [snapshot]
    url = f"/v1/shares/public/{snapshot['share_token']}"
    published = saved(client.get(url))
    assert [(row["sender_name"], row["sender_type"], row["content"]) for row in published["messages"]] == [
        ("human:Ann", "human", "First chat"),
        ("openagents:agent-alpha", "agent", "Second chat"),
    ]

    db.add(snapshot_event(workspace, channel, "after-snapshot", 4000, "human:Ann", "A later chat"))
    db.commit()
    assert saved(client.get(url)) == published

    assert saved(client.delete(f"/v1/shares/{snapshot['id']}", headers=headers, params=query)) == {
        "id": snapshot["id"], "status": "deleted",
    }
    assert saved(client.get("/v1/shares", headers=headers, params=query)) == []
    assert client.get(url).status_code == 404
    with Session(db.get_bind()) as reader:
        assert reader.get(ShareSnapshot, snapshot["id"]).status == "deleted"


def test_legacy_snapshot_refuses_a_room_without_chat(client, db, workspace):
    """characterization; split in P2–P4. Status-only history produces no snapshot."""
    channel = snapshot_room(db, workspace)
    db.add(snapshot_event(workspace, channel, "status-only", 1000, "openagents:agent-alpha", "Status", "status"))
    db.commit()

    response = client.post("/v1/shares", headers=machine(workspace),
                           json={"network": workspace["id"], "channel": channel})

    assert response.status_code == 400
    assert response.json() == {"code": 400, "message": "No chat messages found in this channel", "data": None}
    with Session(db.get_bind()) as reader:
        assert reader.scalar(select(ShareSnapshot.id).where(ShareSnapshot.workspace_id == workspace["id"])) is None
