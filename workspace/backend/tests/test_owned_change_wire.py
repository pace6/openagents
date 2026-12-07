"""Production entry paths for file and knowledge change records."""

import json

from app import cache
from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import Workspace
from app.services.agent_stream import ui_wake_channel


def test_bearer_only_file_and_knowledge_have_different_recording_credentials(client, db, workspace, monkeypatch):
    owner = "record-owner@example.test"
    db.get(Workspace, workspace["id"]).creator_email = owner
    db.commit()
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "owned-records-test-session-secret")
    bearer, _ = mint_workspace_session({"email": owner})
    headers = {"Authorization": f"Bearer {bearer}"}
    published = []
    monkeypatch.setattr(cache, "publish_event", lambda channel, body: published.append((channel, body)))

    upload = client.post("/v1/files", data={"network": workspace["id"]},
                         files={"file": ("record.md", b"record", "text/markdown")}, headers=headers)
    assert upload.status_code == 200, upload.text
    entry = client.post("/v1/knowledge", json={
        "network": workspace["id"], "title": "Bearer note", "content": "the body",
    }, headers=headers)
    assert entry.status_code == 200, entry.text
    entry_id = entry.json()["data"]["id"]
    get_entry = client.get(f"/v1/knowledge/{entry_id}", headers=headers)
    assert get_entry.status_code == 200, get_entry.text
    assert get_entry.json()["data"]["content"] == "the body"

    event_headers = {"X-Workspace-Token": workspace["token"]}
    file_events = client.get("/v1/events", params={
        "network": workspace["id"], "type": "workspace.file.uploaded",
    }, headers=event_headers).json()["data"]["events"]
    (file_event,) = file_events
    assert file_event["target"] == "core" and file_event["visibility"] == "channel"
    assert file_event["payload"]["file_id"] == upload.json()["data"]["id"]
    entry_events = client.get("/v1/events", params={
        "network": workspace["id"], "type": "workspace.knowledge.created",
    }, headers=event_headers).json()["data"]["events"]
    assert entry_events == []
    panel = ui_wake_channel(workspace["id"])
    assert [json.loads(body)["topics"] for topic, body in published if topic == panel] == [
        ["discover", "files"], ["knowledge"],
    ]
    assert not [body for topic, body in published if topic == f"ws:{workspace['id']}:events"]
