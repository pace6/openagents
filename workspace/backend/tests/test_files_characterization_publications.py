"""Public archive validation and Files publication paths that reach Browser directly."""

import asyncio
import io
import json
import zipfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.infrastructure.postgres.public_shares import StoredPublicShareArchive
from app.models import FileRecord, Workspace, WorkspaceMember
from app.routers import live_previews
from tests.characterization_helpers import machine, saved
from tests.files_helpers import committed_file_events, observed, store  # noqa: F401
from tests.test_live_previews import URL, _fake_browser

@pytest.fixture
def http(integration_app):
    with_errors = TestClient(integration_app, raise_server_exceptions=False)
    try:
        yield with_errors
    finally:
        with_errors.close()


def _zip(*files, entrypoint="index.html", compression=zipfile.ZIP_STORED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for path, data in files:
            archive.writestr(path, data)
        archive.writestr("__openagents_project__.json", json.dumps({"entrypoint": entrypoint}))
    return out.getvalue()


@pytest.mark.parametrize("case, entrypoint", [
    ("invalid_zip", None), ("oversized_expansion", None), ("missing_entry", None), ("valid_zip", "index.html"),
])
def test_public_archive_entrypoint_reads_only_a_valid_project_bundle(case, entrypoint):
    """PublicShareArchive.entrypoint validates the archive before exposing an entry page."""
    if case == "invalid_zip":
        archive = b"not a zip"
    elif case == "oversized_expansion":
        archive = _zip(("index.html", b"x" * (25 * 1024 * 1024 + 1)), compression=zipfile.ZIP_DEFLATED)
    elif case == "missing_entry":
        archive = _zip(("index.html", b"x"), entrypoint="other.html")
    else:
        archive = _zip(("index.html", b"<p>ok</p>"))
    assert StoredPublicShareArchive().entrypoint(archive) == entrypoint


@pytest.mark.smoke
def test_the_browser_tab_check_skips_a_newer_live_preview_with_deeply_nested_json(
        http, db, workspace, store, monkeypatch):
    _fake_browser(monkeypatch)
    agent = machine(workspace)
    kept = saved(http.post("/v1/live-previews", headers=agent, json={
        "network": workspace["id"], "url": URL, "source": "openagents:agent-alpha", "visibility": "public",
        "title": "Kept"}))
    deep = saved(http.post("/v1/live-previews", headers=agent, json={
        "network": workspace["id"], "url": URL, "source": "openagents:agent-alpha", "visibility": "public",
        "title": "Deep"}))
    record = observed(FileRecord, deep["id"])
    older = db.get(FileRecord, kept["id"])
    older.created_at = record.created_at - timedelta(minutes=1)
    db.commit()
    # The newer record, the first the tab check reads, now holds JSON nested past the decoder's limit.
    nested = b'{"a":' * 100000 + b"1" + b"}" * 100000
    path = store.base_dir / record.storage_key
    path.write_bytes(nested)
    opened = http.post("/v1/browser/tabs", headers=agent, json={
        "network": workspace["id"], "url": URL, "source": "openagents:agent-alpha"})
    assert opened.status_code == 409, opened.text
    assert opened.json()["data"] == {"error_code": "live_preview_exists", "live_preview_id": kept["id"]}


@pytest.mark.smoke
def test_publication_commits_its_record_and_event_before_browser_close(db, store, monkeypatch):
    """The preview publication handoff waits for the file and event commits before Browser."""
    from app.database import SessionLocal

    workspace = Workspace(name="Preview handoff", password_hash="preview-test-token")
    db.add(workspace)
    db.flush()
    wid, token = str(workspace.id), workspace.password_hash
    agent = "openagents:agent-alpha"
    db.add(WorkspaceMember(workspace_id=wid, agent_name="agent-alpha", status="online"))
    db.commit()
    seen = []

    async def close_tabs(_db, closed_workspace, url, credential):
        assert (str(closed_workspace.id), url, credential) == (wid, URL, token)
        with SessionLocal() as other:
            rows = other.scalars(select(FileRecord).where(FileRecord.workspace_id == wid)).all()
            seen.append([(row.id, row.owner, row.uploaded_by) for row in rows])
        assert [kind for kind, _ in committed_file_events({"id": wid})] == ["workspace.file.uploaded"]
        return ["closed-tab"]

    monkeypatch.setattr(live_previews, "close_duplicate_tabs", close_tabs)
    body = live_previews.PublishLivePreview(network=wid, url=URL, source=agent, visibility="private")
    data = asyncio.run(live_previews.publish_and_tidy(body, None, db, token, None))["data"]
    assert data["closed_browser_tabs"] == ["closed-tab"]
    assert seen == [[(data["id"], agent, agent)]]
