"""Characterize failed and refused owned change records on production entries."""

import hashlib
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import BrowserContext, BrowserTab, EventRecord, FileRecord, Workspace
from app.storage import LocalFileStore


@pytest.fixture
def http(integration_app):
    with_response = TestClient(integration_app, raise_server_exceptions=False)
    try:
        yield with_response
    finally:
        with_response.close()


@pytest.fixture
def browser(monkeypatch):
    manager = MagicMock()
    manager.is_cloud_for.return_value = False
    manager.get_session_id.return_value = None
    manager.get_live_url.return_value = None
    manager.open_tab = AsyncMock(return_value={"url": "https://example.com/", "title": "Example"})
    manager.probe_session = AsyncMock(return_value={"status": "alive"})
    manager.reconnect = AsyncMock()
    manager.create_bb_context = AsyncMock(return_value="test-provider-context")
    monkeypatch.setattr("app.routers.browser.BROWSERFABRIC_API_KEY", "test-browser-key")
    monkeypatch.setattr("app.browser.BrowserManager.get", lambda: manager)
    return manager


@pytest.fixture
def storage(monkeypatch, tmp_path):
    store = LocalFileStore(str(tmp_path))
    monkeypatch.setattr("app.storage.get_file_store", lambda: store)
    return store


def token_headers(workspace):
    return {"X-Workspace-Token": workspace["token"]}


def stale_token_with_bearer(monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "change-refusal-test-session-secret")
    bearer, _ = mint_workspace_session({"email": "test@example.com"})
    return {"Authorization": f"Bearer {bearer}", "X-Workspace-Token": "stale-test-token"}


def reject_event(db, kind, *, payload_match=None):
    match = ""
    if payload_match is not None:
        field, value = payload_match
        match = f" AND json_extract(NEW.payload, '$.{field}') = '{value}'"
    db.execute(text(f"""
        CREATE TRIGGER refused_change BEFORE INSERT ON events
        WHEN NEW.type = '{kind}'{match}
        BEGIN SELECT RAISE(ABORT, 'test database rejected event append'); END
    """))
    db.commit()


def events(db, workspace, kind):
    return db.scalars(select(EventRecord).where(
        EventRecord.network_id == workspace["id"], EventRecord.type == kind,
    )).all()


def upload(http, workspace, headers, contents):
    return http.post("/v1/files", data={"network": workspace["id"]}, headers=headers,
                     files={"file": ("review.md", contents, "text/markdown")})


def test_open_event_append_failure(http, workspace, db, browser, caplog):
    reject_event(db, "workspace.browser.tab.opened")
    response = http.post("/v1/browser/tabs", json={
        "network": workspace["id"], "url": "https://example.com/",
    }, headers=token_headers(workspace))
    row = db.scalars(select(BrowserTab).where(BrowserTab.workspace_id == workspace["id"])).one()
    assert row.status == "active"
    assert events(db, workspace, "workspace.browser.tab.opened") == []
    assert "test database rejected event append" in caplog.text
    print(f"open: HTTP {response.status_code}, active tab saved, zero open events")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["id"] == row.id


def seed_browser_tab(db, workspace, *, idle_hours=0):
    row = BrowserTab(
        workspace_id=workspace["id"], url="https://example.com/", status="active",
        created_by="human:test@example.com", shared_with=[],
        last_active_at=datetime.now(timezone.utc) - timedelta(hours=idle_hours),
    )
    db.add(row)
    db.commit()
    return row


def test_file_replacement_event_append_failure(http, workspace, db, storage):
    original = b"old"
    made = upload(http, workspace, token_headers(workspace), original)
    assert made.status_code == 200, made.text
    file_id = made.json()["data"]["id"]
    reject_event(db, "workspace.file.updated")

    response = http.put(f"/v1/files/{file_id}/content", headers=token_headers(workspace), json={
        "network": workspace["id"], "content": "new", "base_sha256": hashlib.sha256(original).hexdigest(),
    })
    row = db.get(FileRecord, file_id)
    assert row and storage.read(row.storage_key) == b"new"
    assert events(db, workspace, "workspace.file.updated") == []
    print(f"replace: HTTP {response.status_code}, same file id with new bytes, zero update events")
    assert response.status_code == 500, response.text


def test_upload_refuses_only_the_event_credential(http, workspace, db, storage, monkeypatch):
    response = upload(http, workspace, stale_token_with_bearer(monkeypatch), b"orphaned")
    assert response.status_code == 200, response.text
    file_id = response.json()["data"]["id"]
    assert db.get(FileRecord, file_id) is None
    assert events(db, workspace, "workspace.file.uploaded") == []
    (blob,) = storage.base_dir.joinpath(workspace["id"], file_id).glob("*")
    assert blob.read_bytes() == b"orphaned"
    print("refused upload: HTTP 200, zero file rows or events, uploaded bytes left in storage")


def test_persist_refuses_only_the_event_credential(http, workspace, db, browser, monkeypatch):
    tab_id = seed_browser_tab(db, workspace).id
    browser.is_cloud_for.return_value = True
    response = http.post(f"/v1/browser/tabs/{tab_id}/persist", json={"name": "Rejected context"},
                         headers=stale_token_with_bearer(monkeypatch))
    assert response.status_code == 200, response.text
    browser.create_bb_context.assert_awaited_once_with(session_id=None, tab_id=tab_id)
    context_id = response.json()["data"]["context"]["id"]
    db.expire_all()
    assert db.get(BrowserContext, context_id) is None and db.get(BrowserTab, tab_id).context_id is None
    assert events(db, workspace, "workspace.browser.context.created") == []
    print("refused persist: HTTP 200, provider created context, zero context rows or events, tab unchanged")
