"""Public archive validation and Files publication paths that reach Browser directly."""

import io
import json
import zipfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.infrastructure.postgres.public_shares import StoredPublicShareArchive
from app.models import BrowserTab, FileRecord
from tests.characterization_helpers import machine, saved
from tests.files_helpers import committed_file_events, observed, store  # noqa: F401
from tests.test_live_previews import URL, _fake_browser

NOT_A_PREVIEW = "Live preview not available."


@pytest.fixture
def http(integration_app):
    with_errors = TestClient(integration_app, raise_server_exceptions=False)
    try:
        yield with_errors
    finally:
        with_errors.close()


def _refused(response):
    return response.status_code, response.json().get("detail")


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
def test_a_live_preview_whose_stored_json_nests_too_deep_is_missing_and_skipped_by_the_tab_check(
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
    base = f"/v1/live-previews/{deep['id']}"
    query = f"?network={workspace['id']}"
    assert _refused(http.get(base + query, headers=agent)) == (404, NOT_A_PREVIEW)
    assert _refused(http.get(base + "/status" + query, headers=agent)) == (404, NOT_A_PREVIEW)
    assert _refused(http.put(base, headers=agent, json={
        "network": workspace["id"], "url": URL, "source": "openagents:agent-alpha"})) == (404, NOT_A_PREVIEW)
    opened = http.post("/v1/browser/tabs", headers=agent, json={
        "network": workspace["id"], "url": URL, "source": "openagents:agent-alpha"})
    assert opened.status_code == 409, opened.text
    assert opened.json()["data"] == {"error_code": "live_preview_exists", "live_preview_id": kept["id"]}


@pytest.mark.smoke
def test_a_live_previews_agent_tabs_are_closed_after_its_record_and_event_commit(
        client, db, workspace, store, monkeypatch):
    from app.database import SessionLocal

    manager = _fake_browser(monkeypatch)
    tab = BrowserTab(workspace_id=workspace["id"], url="https://ray-retired-actual-advocate.trycloudflare.com/blog",
                     created_by="openagents:agent-alpha")
    db.add(tab)
    db.commit()
    seen = []

    async def close_tab(*args, **kwargs):
        # At the browser transport: what another connection sees when the tab is closed.
        with SessionLocal() as other:
            seen.append((other.scalar(select(func.count()).select_from(FileRecord)),
                         [kind for kind, _ in committed_file_events(workspace)]))
        return True, None

    manager.close_tab.side_effect = close_tab
    data = saved(client.post("/v1/live-previews", headers=machine(workspace), json={
        "network": workspace["id"], "url": URL, "source": "openagents:agent-alpha", "visibility": "private"}))
    assert data["closed_browser_tabs"] == [tab.id]
    assert seen == [(1, ["workspace.file.uploaded"])]
    assert observed(BrowserTab, tab.id).status == "closed"
    record = observed(FileRecord, data["id"])
    assert (record.owner, record.uploaded_by) == ("openagents:agent-alpha", "openagents:agent-alpha")
