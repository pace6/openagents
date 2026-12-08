"""Characterizations of the Files publications (#139 track B, push 4).

A web project and a live preview are each one file record holding their content: a project's
bundle, a preview's URL and title. These pins run the production HTTP entries with real
credentials, read what was committed from another connection, and pin what 83434bd9 does:

- what a publish stores, owns and records, and what its answer carries;
- the refusal order of a publish and of an update;
- an update keeps the record's room and visibility, whatever the request asks;
- the event of a publish presents the shared Workspace credential as it is after the
  publish's commit, or the request's own token unchanged;
- a publish's answer and event carry the record as it is after the old content is dropped:
  a change another request commits during that drop shows in both;
- a live preview's agent tabs are closed after its record and event are committed.

The requests that compete around a held storage save are pinned on PostgreSQL, whose row lock
an update takes: test_files_characterization_publications_postgres.py.
"""

import base64
import hashlib
import io
import json
import uuid
import zipfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from app import storage
from app.models import BrowserTab, Channel, FileRecord, Workspace
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.files_helpers import committed_file_events, file_events, observed, outside_world, store  # noqa: F401
from tests.test_live_previews import URL, _fake_browser
from tests.test_web_projects import body as project_body

pytestmark = pytest.mark.smoke

PROJECT_TYPE = "application/vnd.openagents.web-project+zip"
PREVIEW_TYPE = "application/vnd.openagents.live-preview+json"
NOT_A_PROJECT = "Project not available."
NOT_A_PREVIEW = "Live preview not available."


@pytest.fixture
def http(integration_app):
    with_errors = TestClient(integration_app, raise_server_exceptions=False)
    try:
        yield with_errors
    finally:
        with_errors.close()


def _room(db, ws, name="r1", visibility="public", status="active"):
    db.add(Channel(workspace_id=ws["id"], name=name, title=name.upper(), visibility=visibility, status=status))
    db.commit()


def _stored_keys(store):
    return {p.relative_to(store.base_dir).as_posix() for p in store.base_dir.rglob("*") if p.is_file()}


def _revision(key):
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def _refused(response):
    return response.status_code, response.json().get("detail")


def _grant(db, ws, fid, email, rights):
    from app.services.access_model import create_grant

    create_grant(db, ws["id"], resource_kind="file", resource_id=fid, grantee_kind="human",
                 grantee_id=email, rights=rights, granted_by="mia@issue.test")
    db.commit()


# -- web projects ------------------------------------------------------------------------

def test_a_web_project_publish_stores_its_bundle_record_and_event(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    _room(db, workspace)
    made = saved(client.post("/v1/web-projects", headers=mia,
                             json=project_body(workspace, channel_name="r1", visibility="inherit")))
    record = observed(FileRecord, made["id"])
    assert (record.owner, record.uploaded_by, record.channel_name, record.visibility) == (
        "human:mia@issue.test", "human:mia@issue.test", "r1", None)
    assert (record.filename, record.content_type, record.status) == ("Dashboard.webproject.zip", PROJECT_TYPE, "active")
    data = store.read(record.storage_key)
    assert record.size == len(data)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        manifest = json.loads(archive.read("__openagents_project__.json"))
    assert manifest == {"entrypoint": "index.html", "files": sorted(
        ["index.html", "assets/chart.svg", "assets/site.css", "assets/app.js", "data.json"])}
    assert made == {"id": record.id, "filename": "Dashboard.webproject.zip", "revision": _revision(record.storage_key),
                    "entrypoint": "index.html", "file_count": 5}
    assert committed_file_events(workspace) == [("workspace.file.uploaded", {
        "file_id": record.id, "filename": "Dashboard.webproject.zip", "content_type": PROJECT_TYPE,
        "size": record.size})]
    assert [(source, target) for _, source, target, _ in file_events(db, workspace)] == [
        ("human:mia@issue.test", "channel/r1")]
    info = saved(client.get(f"/v1/web-projects/{record.id}?network={workspace['id']}", headers=mia))
    assert info == {"id": record.id, "revision": made["revision"]}
    # The stored bundle's name is not the record's id.
    assert record.id not in record.storage_key


def test_a_web_project_create_refuses_an_unseen_room_then_inherit_without_a_room_then_a_blank_title(
        client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    _room(db, workspace, "secret", visibility="private")
    _room(db, workspace, "gone", status="deleted")
    url = "/v1/web-projects"
    blank_and_broken = {"title": "  ", "entrypoint": "missing.html"}
    for room in ("secret", "gone", "dm:human:ben@issue.test"):
        assert _refused(client.post(url, headers=mia, json=project_body(
            workspace, channel_name=room, visibility="inherit", **blank_and_broken))) == (404, "Thread not available.")
    assert _refused(client.post(url, headers=mia, json=project_body(
        workspace, visibility="inherit", **blank_and_broken))) == (400, "Select a thread to inherit its sharing.")
    assert _refused(client.post(url, headers=mia, json=project_body(
        workspace, visibility="private", **blank_and_broken))) == (400, "Enter a project name.")
    assert _refused(client.post(url, headers=mia, json=project_body(
        workspace, visibility="private", entrypoint="missing.html"))) == (400, "The entry page was not included in the project.")
    assert db.scalars(select(FileRecord)).all() == [] and _stored_keys(store) == set()
    assert committed_file_events(workspace) == []
    # A room with no thread row has nothing to protect; an empty room name is kept as given.
    ghost = saved(client.post(url, headers=mia, json=project_body(workspace, channel_name="ghost", visibility="inherit")))
    empty = saved(client.post(url, headers=mia, json=project_body(workspace, channel_name="", visibility="private")))
    assert (observed(FileRecord, ghost["id"]).channel_name, observed(FileRecord, empty["id"]).channel_name) == ("ghost", "")
    assert [target for _, _, target, _ in file_events(db, workspace)] == ["channel/ghost", "core"]


def test_a_web_project_update_refuses_unseen_then_unactable_then_a_stale_revision_then_a_bad_bundle(
        client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    ben = sign_in(workspace, "ben")
    made = saved(client.post("/v1/web-projects", headers=mia, json=project_body(workspace, visibility="private")))
    first_key = observed(FileRecord, made["id"]).storage_key
    url = f"/v1/web-projects/{made['id']}"
    stale = project_body(workspace, title="  ", entrypoint="missing.html", expected_revision="stale")
    assert _refused(client.put(url, headers=ben, json=stale)) == (404, NOT_A_PROJECT)
    _grant(db, workspace, made["id"], "ben@issue.test", ["read"])
    assert _refused(client.put(url, headers=ben, json=stale)) == (403, "You cannot update this project.")
    assert _refused(client.put(url, headers=mia, json=stale)) == (
        409, "The project changed. Refresh it before uploading an update.")
    current = made["revision"]
    assert _refused(client.put(url, headers=mia, json={**stale, "expected_revision": current})) == (
        400, "Enter a project name.")
    assert _refused(client.put(url, headers=mia, json=project_body(
        workspace, entrypoint="missing.html", expected_revision=current))) == (
        400, "The entry page was not included in the project.")
    # A record that is not a project, or not active, is not one to update.
    db.get(FileRecord, made["id"]).content_type = "application/zip"
    db.commit()
    assert _refused(client.put(url, headers=mia, json=project_body(workspace, expected_revision=current))) == (
        404, NOT_A_PROJECT)
    db.get(FileRecord, made["id"]).content_type = PROJECT_TYPE
    db.commit()
    record = observed(FileRecord, made["id"])
    assert (record.storage_key, record.filename) == (first_key, "Dashboard.webproject.zip")
    assert _stored_keys(store) == {first_key}
    assert [kind for kind, _ in committed_file_events(workspace)] == ["workspace.file.uploaded"]


def test_a_web_project_update_keeps_its_room_and_visibility_and_takes_its_new_title(
        client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    ben = sign_in(workspace, "ben")
    made = saved(client.post("/v1/web-projects", headers=mia, json=project_body(workspace, visibility="private")))
    first_key = observed(FileRecord, made["id"]).storage_key
    _grant(db, workspace, made["id"], "ben@issue.test", ["read", "act"])
    # Ben may act on it: he updates it, asking for another room and for public.
    updated = saved(client.put(f"/v1/web-projects/{made['id']}", headers=ben, json=project_body(
        workspace, title="  Next  ", channel_name="nowhere", visibility="public", expected_revision=made["revision"])))
    record = observed(FileRecord, made["id"])
    assert (record.filename, record.channel_name, record.visibility, record.owner, record.uploaded_by) == (
        "Next.webproject.zip", None, "private", "human:mia@issue.test", "human:mia@issue.test")
    assert record.storage_key != first_key and _stored_keys(store) == {record.storage_key}
    assert updated == {"id": made["id"], "filename": "Next.webproject.zip", "revision": _revision(record.storage_key),
                       "entrypoint": "index.html", "file_count": 5}
    assert [(kind, source, target, payload["filename"]) for kind, source, target, payload in file_events(db, workspace)] == [
        ("workspace.file.uploaded", "human:mia@issue.test", "core", "Dashboard.webproject.zip"),
        ("workspace.file.uploaded", "human:ben@issue.test", "core", "Next.webproject.zip")]


def _zip(*files, entrypoint="index.html", compression=zipfile.ZIP_STORED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for path, data in files:
            archive.writestr(path, data)
        archive.writestr("__openagents_project__.json", json.dumps({"entrypoint": entrypoint}))
    return out.getvalue()


def test_a_public_share_refuses_a_web_project_whose_stored_bundle_is_not_valid(client, db, workspace, store, sign_in):
    # Public shares open a web project's bundle by the archive rules: not a zip, more than 25 MB
    # of files, or an entry page the bundle does not hold is a bundle that is not valid.
    mia = sign_in(workspace, "mia")
    made = saved(client.post("/v1/web-projects", headers=mia, json=project_body(workspace, visibility="private")))
    path = store.base_dir / observed(FileRecord, made["id"]).storage_key
    oversized = _zip(("index.html", b"x" * (25 * 1024 * 1024 + 1)), compression=zipfile.ZIP_DEFLATED)
    for data in (b"not a zip", oversized, _zip(("index.html", b"x"), entrypoint="other.html")):
        path.write_bytes(data)
        refused = client.post("/v1/public-shares", headers=mia, json={
            "network": workspace["id"], "kind": "file", "id": made["id"]})
        assert refused.status_code == 400 and "This web project's bundle is invalid" in refused.text, refused.text
    path.write_bytes(_zip(("index.html", b"<p>ok</p>")))
    shared = client.post("/v1/public-shares", headers=mia, json={
        "network": workspace["id"], "kind": "file", "id": made["id"]})
    assert shared.status_code == 200, shared.text


# -- live previews -----------------------------------------------------------------------

def test_a_live_preview_publish_stores_its_url_and_title_record_and_event(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    _room(db, workspace)
    made = saved(client.post("/v1/live-previews", headers=mia,
                             json={"network": workspace["id"], "url": f"  {URL}  ", "channel_name": "r1"}))
    record = observed(FileRecord, made["id"])
    host = "ray-retired-actual-advocate.trycloudflare.com"
    assert made == {"id": record.id, "title": host, "url": URL, "closed_browser_tabs": []}
    assert (record.owner, record.uploaded_by, record.channel_name, record.visibility, record.filename,
            record.content_type) == ("human:mia@issue.test", "human:mia@issue.test", "r1", None,
                                     f"{host}.livepreview.json", PREVIEW_TYPE)
    assert json.loads(store.read(record.storage_key)) == {"url": URL, "title": host}
    assert committed_file_events(workspace) == [("workspace.file.uploaded", {
        "file_id": record.id, "filename": f"{host}.livepreview.json", "content_type": PREVIEW_TYPE,
        "size": record.size})]
    info = saved(client.get(f"/v1/live-previews/{record.id}?network={workspace['id']}", headers=mia))
    assert info == {"id": record.id, "url": URL, "title": host, "can_update": True}


def test_a_live_preview_refuses_a_bad_url_first_then_as_a_web_project_does(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    ben = sign_in(workspace, "ben")
    _room(db, workspace, "secret", visibility="private")
    url = "/v1/live-previews"
    bad = {"network": workspace["id"], "url": "http://example.com/"}
    use_https = ("Use an https address. Browsers block plain http pages inside the workspace; "
                 "a tunnel such as cloudflared gives your local server an https address.")
    assert _refused(client.post(url, headers=mia, json={**bad, "channel_name": "secret"})) == (400, use_https)
    assert _refused(client.post(url, headers=mia, json={**bad, "url": URL, "channel_name": "secret"})) == (
        404, "Thread not available.")
    assert _refused(client.post(url, headers=mia, json={**bad, "url": URL})) == (
        400, "Select a thread to inherit its sharing.")
    made = saved(client.post(url, headers=mia, json={**bad, "url": URL, "visibility": "private", "title": "Signup"}))
    target = f"{url}/{made['id']}"
    assert _refused(client.put(target, headers=ben, json=bad)) == (400, use_https)
    assert _refused(client.put(target, headers=ben, json={**bad, "url": URL})) == (404, NOT_A_PREVIEW)
    _grant(db, workspace, made["id"], "ben@issue.test", ["read"])
    assert _refused(client.put(target, headers=ben, json={**bad, "url": URL})) == (
        403, "You cannot update this live preview.")
    assert [kind for kind, _ in committed_file_events(workspace)] == ["workspace.file.uploaded"]


def test_a_live_preview_update_keeps_its_title_room_and_visibility(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    _room(db, workspace)
    made = saved(client.post("/v1/live-previews", headers=mia, json={
        "network": workspace["id"], "url": URL, "title": "Signup", "channel_name": "r1"}))
    first_key = observed(FileRecord, made["id"]).storage_key
    other = "https://other.example.test/"
    # No title: the stored preview's title is kept.
    kept = saved(client.put(f"/v1/live-previews/{made['id']}", headers=mia, json={
        "network": workspace["id"], "url": other, "title": "   ", "channel_name": "nowhere", "visibility": "public"}))
    record = observed(FileRecord, made["id"])
    assert kept == {"id": made["id"], "title": "Signup", "url": other, "closed_browser_tabs": []}
    assert (record.filename, record.channel_name, record.visibility) == ("Signup.livepreview.json", "r1", None)
    assert _stored_keys(store) == {record.storage_key} and record.storage_key != first_key
    assert json.loads(store.read(record.storage_key)) == {"url": other, "title": "Signup"}
    # A stored preview that no longer reads refuses an update without a title, not one with a title.
    store.delete(record.storage_key)
    target = f"/v1/live-previews/{made['id']}"
    assert _refused(client.put(target, headers=mia, json={"network": workspace["id"], "url": URL})) == (
        404, NOT_A_PREVIEW)
    renamed = saved(client.put(target, headers=mia, json={"network": workspace["id"], "url": URL, "title": "Again"}))
    assert renamed["title"] == "Again" and observed(FileRecord, made["id"]).filename == "Again.livepreview.json"
    assert len(committed_file_events(workspace)) == 3


def test_a_titleless_live_previews_ipv6_zone_keeps_its_case(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    url = "https://[fe80::1%25En0]/"
    made = saved(client.post("/v1/live-previews", headers=mia, json={
        "network": workspace["id"], "url": url, "visibility": "private"}))
    record = observed(FileRecord, made["id"])
    assert made["title"] == "fe80::1%25En0"
    assert record.filename == "fe80::1%25En0.livepreview.json"
    assert json.loads(store.read(record.storage_key)) == {"url": url, "title": "fe80::1%25En0"}
    assert [p["filename"] for _, p in committed_file_events(workspace)] == ["fe80::1%25En0.livepreview.json"]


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


# -- the event's credential ----------------------------------------------------------------

def _rotate_after_the_publish_commit(ws, content_type):
    """After the commit that adds the first record of `content_type`, another connection gives
    the Workspace a new shared credential. Returns the credentials set and the listener."""
    from app.database import SessionLocal

    engine = SessionLocal.kw["bind"]
    rotations = []

    def rotate(session):
        if rotations:
            return
        with engine.connect() as other:
            made = other.scalar(select(func.count()).select_from(FileRecord).where(
                FileRecord.workspace_id == ws["id"], FileRecord.content_type == content_type))
        if made:
            token = f"rotated-{uuid.uuid4().hex}"
            with engine.begin() as other:
                other.execute(update(Workspace).where(Workspace.id == ws["id"]).values(password_hash=token))
            rotations.append(token)

    event.listen(Session, "after_commit", rotate)
    return rotations, lambda: event.remove(Session, "after_commit", rotate)


@pytest.mark.parametrize("kind", ["web_project", "live_preview"])
def test_a_publications_event_presents_the_shared_credential_as_it_is_after_the_commit(
        client, db, workspace, store, sign_in, kind):
    mia = sign_in(workspace, "mia")
    if kind == "web_project":
        url, content_type, payload = "/v1/web-projects", PROJECT_TYPE, project_body(workspace, visibility="private")
    else:
        url, content_type, payload = "/v1/live-previews", PREVIEW_TYPE, {
            "network": workspace["id"], "url": URL, "visibility": "private"}
    rotations, stop = _rotate_after_the_publish_commit(workspace, content_type)
    try:
        made = saved(client.post(url, headers=mia, json=payload))
    finally:
        stop()
    assert len(rotations) == 1
    # A bearer-only request presents the shared credential read after its commit: the new one.
    assert [p["file_id"] for _, p in committed_file_events(workspace)] == [made["id"]]


@pytest.mark.parametrize("kind", ["web_project", "live_preview"])
def test_a_publications_event_presents_the_requests_own_token_unchanged(client, db, workspace, store, sign_in, kind):
    mia = sign_in(workspace, "mia") | machine(workspace)
    if kind == "web_project":
        url, content_type, payload = "/v1/web-projects", PROJECT_TYPE, project_body(workspace, visibility="private")
    else:
        url, content_type, payload = "/v1/live-previews", PREVIEW_TYPE, {
            "network": workspace["id"], "url": URL, "visibility": "private"}
    rotations, stop = _rotate_after_the_publish_commit(workspace, content_type)
    try:
        made = saved(client.post(url, headers=mia, json=payload))
    finally:
        stop()
    assert len(rotations) == 1
    # The token the request sent no longer opens the Workspace: the publish stays, with no event.
    assert observed(FileRecord, made["id"]).status == "active"
    assert committed_file_events(workspace) == []


# -- the old content's drop ----------------------------------------------------------------

class DropWatch:
    """The Workspace's file store; when it drops the content named `key`, it first runs `during`."""

    def __init__(self, store, key, during):
        self.store, self.key, self.during = store, key, during

    def __getattr__(self, name):
        return getattr(self.store, name)

    def delete(self, key):
        if key == self.key:
            self.during()
        return self.store.delete(key)


def _uploads(ws):
    return [p for kind, p in committed_file_events(ws) if kind == "workspace.file.uploaded"]


def test_a_web_project_updates_answer_and_event_carry_a_publication_committed_during_the_old_contents_drop(
        http, db, workspace, store, sign_in, monkeypatch):
    mia = sign_in(workspace, "mia")
    made = saved(http.post("/v1/web-projects", headers=mia, json=project_body(workspace, visibility="private")))
    first_key = observed(FileRecord, made["id"]).storage_key
    others = []

    def publish_another():
        # A has committed: B reads its revision and publishes a larger bundle under another title.
        current = saved(http.get(f"/v1/web-projects/{made['id']}?network={workspace['id']}", headers=mia))
        bigger = project_body(workspace, title="Other", expected_revision=current["revision"])
        bigger["files"] = bigger["files"] + [{"path": "extra.txt",
                                              "content_base64": base64.b64encode(b"x" * 4096).decode()}]
        others.append(http.put(f"/v1/web-projects/{made['id']}", headers=mia, json=bigger))

    monkeypatch.setattr(storage, "_store", DropWatch(store, first_key, publish_another))
    updated = saved(http.put(f"/v1/web-projects/{made['id']}", headers=mia, json=project_body(
        workspace, title="Next", expected_revision=made["revision"])))
    (other,) = others
    assert other.status_code == 200, other.text
    record = observed(FileRecord, made["id"])
    assert record.filename == "Other.webproject.zip"
    assert _revision(record.storage_key) == other.json()["data"]["revision"]
    # A wrote "Next.webproject.zip"; its answer and its event carry B's committed record.
    assert (updated["filename"], updated["revision"]) == ("Other.webproject.zip", _revision(record.storage_key))
    assert _uploads(workspace)[-1] == {"file_id": made["id"], "filename": "Other.webproject.zip",
                                       "content_type": PROJECT_TYPE, "size": record.size}
    assert record.size == len(store.read(record.storage_key))
    assert [p["filename"] for p in _uploads(workspace)] == [
        "Dashboard.webproject.zip", "Other.webproject.zip", "Other.webproject.zip"]


def test_a_live_preview_updates_event_carries_a_publication_committed_during_the_old_contents_drop(
        http, db, workspace, store, sign_in, monkeypatch):
    mia = sign_in(workspace, "mia")
    made = saved(http.post("/v1/live-previews", headers=mia, json={
        "network": workspace["id"], "url": URL, "visibility": "private", "title": "Signup"}))
    first_key = observed(FileRecord, made["id"]).storage_key
    others = []
    longer = "https://a-much-longer-host-name.example.test/with/a/longer/path"

    def publish_another():
        others.append(http.put(f"/v1/live-previews/{made['id']}", headers=mia, json={
            "network": workspace["id"], "url": longer, "title": "Other title"}))

    monkeypatch.setattr(storage, "_store", DropWatch(store, first_key, publish_another))
    updated = saved(http.put(f"/v1/live-previews/{made['id']}", headers=mia, json={
        "network": workspace["id"], "url": URL, "title": "Next"}))
    (other,) = others
    assert other.status_code == 200, other.text
    record = observed(FileRecord, made["id"])
    assert json.loads(store.read(record.storage_key)) == {"url": longer, "title": "Other title"}
    assert record.size == len(store.read(record.storage_key))
    # A's answer names what A asked for; A's event carries B's committed record.
    assert (updated["title"], updated["url"]) == ("Next", URL)
    assert _uploads(workspace)[-1] == {"file_id": made["id"], "filename": "Other title.livepreview.json",
                                       "content_type": PREVIEW_TYPE, "size": record.size}
    assert [p["filename"] for p in _uploads(workspace)] == [
        "Signup.livepreview.json", "Other title.livepreview.json", "Other title.livepreview.json"]
