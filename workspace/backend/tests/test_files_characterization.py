"""Production-wire characterizations of the Files REST entries (#139 track B, push 1).

Each test pins v79 behaviour through the HTTP routes: the answer, the rows, the
stored content and the file events. Oddities are pinned as they are
(map-files.md §3); a change to any of them is a separate decision.
"""

import hashlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import config
from app.models import EventRecord, FileRecord
from app.services.access_model import create_grant
from app.services.chat_files import day
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.files_helpers import (
    add_file, at_each_write, committed_file_events, event_types, fake_download, file_events, link_revoked,  # noqa: F401
    observed, outside_world, public_link, refuse_writes, row, store,  # noqa: F401
)


def committed_files():
    """Every file record another connection sees."""
    from app.database import SessionLocal

    with SessionLocal() as other:
        found = other.scalars(select(FileRecord)).all()
        other.expunge_all()
        return found


@pytest.fixture
def http(integration_app):
    with_errors = TestClient(integration_app, raise_server_exceptions=False)
    try:
        yield with_errors
    finally:
        with_errors.close()


def upload(client, ws, headers, name="report.md", data=b"# Q3", content_type="text/markdown", **form):
    return client.post("/v1/files", headers=headers, data={"network": ws["id"], **form},
                       files={"file": (name, data, content_type)})


def stale(headers):
    """A valid person bearer next to a Workspace credential that no longer holds."""
    return {**headers, "X-Workspace-Token": "stale-test-token"}


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------

def test_a_single_upload_saves_the_file_and_stages_its_event_in_one_commit(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    got = saved(upload(client, workspace, mia | machine(workspace)))
    assert got["filename"] == f"people/mia@issue.test/{day()}/report.md"
    assert {k: got[k] for k in ("uploaded_by", "channel_name", "owner", "visibility", "effective_visibility",
                                "can_manage", "size", "content_type")} == {
        "uploaded_by": "human:user", "channel_name": None, "owner": "human:mia@issue.test",
        "visibility": "private", "effective_visibility": "private", "can_manage": True, "size": 4,
        "content_type": "text/markdown",
    }
    record = row(db, got["id"])
    assert (record.owner, record.visibility, record.uploaded_by, record.status) == (
        "human:mia@issue.test", "private", "human:user", "active")
    assert store.read(record.storage_key) == b"# Q3"
    assert file_events(db, workspace) == [("workspace.file.uploaded", "human:user", "core", {
        "file_id": got["id"], "filename": got["filename"], "content_type": "text/markdown", "size": 4,
    })]


def test_upload_refusal_order(client, db, workspace, store, monkeypatch):
    monkeypatch.setattr(config, "MAX_FILE_SIZE", 3)
    nowhere = {"network": "no-such-workspace"}
    # Size is refused before the Workspace is looked up; then 404, then 401.
    big = client.post("/v1/files", data=nowhere, files={"file": ("a.txt", b"four", "text/plain")})
    assert (big.status_code, big.json()["message"]) == (400, "File too large. Maximum size: 0MB")
    missing = client.post("/v1/files", data=nowhere, files={"file": ("a.txt", b"ok", "text/plain")})
    assert missing.status_code == 404
    unauthorised = client.post("/v1/files", data={"network": workspace["id"]},
                               files={"file": ("a.txt", b"ok", "text/plain")}, headers={"X-Workspace-Token": "wrong"})
    assert unauthorised.status_code == 401
    bad = client.post("/v1/files/base64", json={"network": "no-such-workspace", "filename": "a.txt",
                                                "content_base64": "abc"})
    assert (bad.status_code, bad.json()["message"]) == (400, "Invalid base64 content")
    # Decoding is not strict: characters outside the alphabet are dropped, so this reaches the lookup.
    lenient = client.post("/v1/files/base64", json={"network": "no-such-workspace", "filename": "a.txt",
                                                    "content_base64": "%%%"})
    assert lenient.status_code == 404
    assert db.scalars(select(FileRecord)).all() == [] and event_types(db, workspace) == []


def test_a_base64_upload_posted_to_the_room_commits_the_file_then_the_message(client, db, workspace, store):
    room = workspace["channel"]["name"]
    got = saved(client.post("/v1/files/base64", headers=machine(workspace), json={
        "network": workspace["id"], "filename": "chart.png", "content_base64": "iVBORw==",
        "content_type": "image/png", "channel_name": room, "source": "openagents:agent-alpha",
        "post_to_channel": True, "caption": "Q3 chart",
    }))
    record = row(db, got["id"])
    assert got["posted_to_channel"] is True
    assert (record.filename.endswith("/chart.png"), record.channel_name, record.owner, record.uploaded_by) == (
        True, room, "openagents:agent-alpha", "openagents:agent-alpha")
    assert file_events(db, workspace) == [("workspace.file.uploaded", "openagents:agent-alpha", f"channel/{room}", {
        "file_id": got["id"], "filename": record.filename, "content_type": "image/png", "size": 4,
    })]
    message = db.scalars(select(EventRecord).where(EventRecord.network_id == workspace["id"],
                                                   EventRecord.type == "workspace.message.posted",
                                                   EventRecord.source == "openagents:agent-alpha")).one()
    assert message.target == f"channel/{room}"
    assert message.payload["content"] == "Q3 chart"
    assert message.payload["attachments"] == [{"file_id": got["id"], "filename": record.filename,
                                               "content_type": "image/png", "size": 4}]


def test_a_single_upload_and_its_event_are_one_commit(http, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)

    def committed(table):
        return table, len(committed_files()), len(committed_file_events(workspace))

    with at_each_write({"files", "events"}, committed) as seen:
        made = saved(upload(http, workspace, mia))
    # At each write of the file and of its event, nothing of the upload is committed; after, both are.
    assert sorted(seen) == [("events", 0, 0), ("files", 0, 0)]
    assert observed(FileRecord, made["id"]) is not None
    assert [kind for kind, _ in committed_file_events(workspace)] == ["workspace.file.uploaded"]
    refuse_writes(db, "events", "INSERT", when="NEW.type = 'workspace.file.uploaded'")
    failed = upload(http, workspace, mia, name="second.md", data=b"second")
    assert failed.status_code == 500
    # The refused event takes the record with it; the content was stored before and stays.
    assert [r.id for r in db.scalars(select(FileRecord)).all()] == [made["id"]]
    kept = {p.name for p in store.base_dir.rglob("*") if p.is_file()}
    assert any(name.endswith("second.md") for name in kept)


def test_a_posted_base64_upload_keeps_its_file_when_the_message_fails(http, db, workspace, store):
    room = workspace["channel"]["name"]
    refuse_writes(db, "events", "INSERT", when="NEW.type = 'workspace.message.posted'")
    answer = http.post("/v1/files/base64", headers=machine(workspace), json={
        "network": workspace["id"], "filename": "chart.png", "content_base64": "iVBORw==",
        "content_type": "image/png", "channel_name": room, "source": "openagents:agent-alpha",
        "post_to_channel": True, "caption": "Q3 chart",
    })
    assert answer.status_code == 500
    # The file and its upload event were committed before the message was tried.
    (record,) = db.scalars(select(FileRecord)).all()
    assert observed(FileRecord, record.id).filename.endswith("/chart.png")
    assert event_types(db, workspace) == ["workspace.file.uploaded"]
    assert db.scalars(select(EventRecord).where(EventRecord.type == "workspace.message.posted",
                                                EventRecord.source == "openagents:agent-alpha")).all() == []


def test_a_batch_commits_its_files_then_records_each_event_on_its_own(http, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ws = workspace["id"]
    saved(http.post("/v1/files/folders", headers=mia, json={"network": ws, "path": "Plans"}))
    # Only the second file's event is refused.
    refuse_writes(db, "events", "INSERT", when="NEW.type = 'workspace.file.uploaded' "
                                                "AND json_extract(NEW.payload, '$.filename') = 'Plans/b.md'")
    with at_each_write({"events"}, lambda table: sorted(r.filename for r in committed_files())) as at_event:
        failed = http.post("/v1/files/upload", headers=mia, data={"network": ws, "path": "Plans"},
                           files=[("files", ("a.md", b"a", "text/markdown")),
                                  ("files", ("b.md", b"b", "text/markdown"))])
    assert failed.status_code == 500
    # When the first event is written, both files are already committed.
    assert at_event == [["Plans/.keep", "Plans/a.md", "Plans/b.md"]]
    # Read from another connection: both files, and the first file's own event, were committed.
    assert sorted(r.filename for r in committed_files()) == ["Plans/.keep", "Plans/a.md", "Plans/b.md"]
    assert [(kind, payload.get("filename")) for kind, payload in committed_file_events(workspace)] == [
        ("workspace.folder.created", None), ("workspace.file.uploaded", "Plans/a.md")]


def test_a_url_upload_records_its_source_and_refuses_a_web_page(client, db, workspace, store, monkeypatch):
    fake_download(monkeypatch, b"%PDF-1.7", "application/pdf")
    got = saved(client.post("/v1/files/from_url", headers=machine(workspace), json={
        "network": workspace["id"], "url": "https://example.com/r/plan.pdf",
    }))
    record = row(db, got["id"])
    assert store.read(record.storage_key) == b"%PDF-1.7" and record.content_type == "application/pdf"
    ((kind, source, target, payload),) = file_events(db, workspace)
    assert (kind, source, target, payload["source_url"]) == (
        "workspace.file.uploaded", "human:user", "core", "https://example.com/r/plan.pdf")
    fake_download(monkeypatch, b"<html>", "text/html", url="https://example.com/")
    page = client.post("/v1/files/from_url", headers=machine(workspace), json={
        "network": workspace["id"], "url": "https://example.com/",
    })
    assert (page.status_code, page.json()["message"]) == (400, "URL returned a web page, not a downloadable file")
    assert len(db.scalars(select(FileRecord)).all()) == 1


# ---------------------------------------------------------------------------
# Roles (map-files.md §3: only move asks for a member)
# ---------------------------------------------------------------------------

def test_a_viewer_changes_what_it_may_act_on_except_by_moving_it(client, db, workspace, store, sign_in):
    vera = sign_in(workspace, "vera", "viewer") | machine(workspace)
    ws = workspace["id"]
    mine = saved(upload(client, workspace, vera, name="draft.md"))
    assert row(db, mine["id"]).owner == "human:vera@issue.test"
    assert saved(client.post("/v1/files/folders", headers=vera, json={"network": ws, "path": "Plans"}))
    batch = saved(client.post("/v1/files/upload", headers=vera, data={"network": ws, "path": "Plans"},
                              files=[("files", ("a.md", b"a", "text/markdown"))]))
    assert batch["uploaded_count"] == 1
    edited = client.put(f"/v1/files/{mine['id']}/content", headers=vera, json={"network": ws, "content": "v2"})
    assert edited.status_code == 200, edited.text
    assert client.patch(f"/v1/files/{mine['id']}", headers=vera,
                        json={"network": ws, "visibility": "public"}).status_code == 200
    moved = client.post(f"/v1/files/{mine['id']}/move", headers=vera, json={"network": ws, "path": "Plans/draft.md"})
    assert (moved.status_code, moved.json()["message"]) == (403, "Only workspace members can move files")
    assert client.patch("/v1/files/folders", headers=vera,
                        json={"network": ws, "path": "Plans", "new_path": "Later"}).status_code == 200
    trashed = saved(client.post("/v1/files/trash", headers=vera, json={"network": ws, "file_ids": [mine["id"]]}))
    entry = trashed["entries"][0]["trash_id"]
    assert saved(client.post("/v1/files/trash/restore", headers=vera, json={"network": ws, "trash_ids": [entry]}))
    again = saved(client.post("/v1/files/trash", headers=vera, json={"network": ws, "file_ids": [mine["id"]]}))
    purged = saved(client.post("/v1/files/trash/purge", headers=vera,
                               json={"network": ws, "trash_ids": [again["entries"][0]["trash_id"]]}))
    assert purged["purged_count"] == 1 and row(db, mine["id"]) is None


# ---------------------------------------------------------------------------
# Organising and the trash
# ---------------------------------------------------------------------------

def test_folder_changes_commit_their_state_then_record_one_event_each(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ws = workspace["id"]
    saved(client.post("/v1/files/folders", headers=mia, json={"network": ws, "path": "Plans"}))
    keep = db.scalars(select(FileRecord).where(FileRecord.filename == "Plans/.keep")).one()
    assert (keep.visibility, keep.owner, keep.uploaded_by, keep.size) == (
        "public", "human:mia@issue.test", "human:user", 0)
    again = client.post("/v1/files/folders", headers=mia, json={"network": ws, "path": "Plans"})
    assert (again.status_code, again.json()["message"]) == (400, 'Folder "Plans" already exists')
    renamed = saved(client.patch("/v1/files/folders", headers=mia,
                                 json={"network": ws, "path": "Plans", "new_path": "Archive/Plans"}))
    assert renamed == {"path": "Archive/Plans", "updated": 1}
    into_itself = client.patch("/v1/files/folders", headers=mia,
                               json={"network": ws, "path": "Archive", "new_path": "Archive/Inner"})
    assert into_itself.status_code == 400
    assert file_events(db, workspace) == [
        ("workspace.folder.created", "human:user", "core", {"path": "Plans"}),
        ("workspace.folder.renamed", "human:user", "core", {"path": "Plans", "new_path": "Archive/Plans", "count": 1}),
    ]


def test_the_legacy_deletes_leave_no_trash_metadata_and_one_names_no_caller(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ws = workspace["id"]
    single = saved(upload(client, workspace, mia, name="single.md"))
    link = public_link(db, workspace, single["id"])
    assert saved(client.delete(f"/v1/files/{single['id']}", headers=mia)) == {"id": single["id"], "status": "deleted"}
    gone = row(db, single["id"])
    assert (gone.status, gone.deleted_at, gone.trash_id, gone.trash_path) == ("deleted", None, None, None)
    assert link_revoked(db, link)
    saved(client.post("/v1/files/folders", headers=mia, json={"network": ws, "path": "Old"}))
    saved(client.post("/v1/files/upload", headers=mia, data={"network": ws, "path": "Old"},
                      files=[("files", ("x.md", b"x", "text/markdown"))]))
    assert saved(client.delete(f"/v1/files/folders?network={ws}&path=Old", headers=mia)) == {"path": "Old", "deleted": 2}
    folder = db.scalars(select(FileRecord).where(FileRecord.filename.like("Old/%"))).all()
    assert {(r.status, r.trash_id, r.deleted_at, r.trash_path) for r in folder} == {("deleted", None, None, None)}
    events = [(kind, source, payload) for kind, source, _, payload in file_events(db, workspace)]
    # The single delete always says human:user, whoever asked.
    assert ("workspace.file.deleted", "human:user", {"file_id": single["id"], "filename": single["filename"]}) in events
    assert events[-1] == ("workspace.folder.deleted", "human:user", {"path": "Old", "count": 2})
    # Each record from a legacy delete is its own trash entry.
    listed = saved(client.get(f"/v1/files/trash?network={ws}", headers=mia))
    assert sorted((e["kind"], e["path"]) for e in listed["entries"]) == [
        ("file", "Old/.keep"), ("file", "Old/x.md"), ("file", single["filename"])]


def test_a_stale_workspace_credential_makes_a_single_delete_answer_200_and_save_nothing(
        client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    made = saved(upload(client, workspace, mia | machine(workspace)))
    answer = client.delete(f"/v1/files/{made['id']}", headers=stale(mia))
    assert answer.status_code == 200 and answer.json()["data"] == {"id": made["id"], "status": "deleted"}
    record = row(db, made["id"])
    assert record.status == "active" and store.read(record.storage_key) == b"# Q3"
    assert event_types(db, workspace) == ["workspace.file.uploaded"]


def test_trash_and_restore_record_one_event_per_entry_in_request_order(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ws = workspace["id"]
    lone = saved(upload(client, workspace, mia, name="lone.md"))
    saved(client.post("/v1/files/folders", headers=mia, json={"network": ws, "path": "Box"}))
    trashed = saved(client.post("/v1/files/trash", headers=mia,
                                json={"network": ws, "file_ids": [lone["id"], "missing"], "paths": ["Box", "Nope"]}))
    assert [(e["kind"], e["path"], e["file_count"]) for e in trashed["entries"]] == [
        ("file", lone["filename"], 1), ("folder", "Box", 0)]
    assert trashed["not_found"] == ["missing", "Nope"]
    record = row(db, lone["id"])
    assert (record.status, record.trash_path) == ("deleted", lone["filename"]) and record.deleted_at is not None
    restored = saved(client.post("/v1/files/trash/restore", headers=mia, json={"network": ws, "all": True}))
    assert restored["restored_count"] == 1
    kinds = [(kind, payload.get("count")) for kind, _, _, payload in file_events(db, workspace)][2:]
    assert kinds[:2] == [("workspace.file.deleted", None), ("workspace.folder.deleted", 1)]
    assert sorted(kinds[2:]) == [("workspace.file.restored", 0), ("workspace.file.restored", 1)]


def test_purge_deletes_the_content_before_its_commit(http, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ws = workspace["id"]
    made = saved(upload(http, workspace, mia))
    key = row(db, made["id"]).storage_key
    entry = saved(http.post("/v1/files/trash", headers=mia, json={"network": ws, "file_ids": [made["id"]]}))
    refuse_writes(db, "files", "DELETE")
    failed = http.post("/v1/files/trash/purge", headers=mia,
                       json={"network": ws, "trash_ids": [entry["entries"][0]["trash_id"]]})
    assert failed.status_code == 500
    assert row(db, made["id"]).status == "deleted"
    with pytest.raises(FileNotFoundError):
        store.read(key)
    assert "workspace.trash.purged" not in event_types(db, workspace)


def test_a_move_commits_then_records_and_a_move_in_place_records_nothing(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ws = workspace["id"]
    saved(client.post("/v1/files/folders", headers=mia, json={"network": ws, "path": "Plans"}))
    made = saved(upload(client, workspace, mia, name="q3.md"))
    moved = saved(client.post(f"/v1/files/{made['id']}/move", headers=mia, json={"network": ws, "path": "plans/q3.md"}))
    assert (moved["filename"], moved["previous_filename"]) == ("Plans/q3.md", made["filename"])
    same = saved(client.post(f"/v1/files/{made['id']}/move", headers=mia, json={"network": ws, "path": "Plans/q3.md"}))
    assert same["previous_filename"] == "Plans/q3.md"
    taken = client.post(f"/v1/files/{made['id']}/move", headers=mia, json={"network": ws, "path": "Plans"})
    assert taken.status_code == 409
    (update,) = [e for e in file_events(db, workspace) if e[0] == "workspace.file.updated"]
    assert update[1:3] == ("human:user", "core")
    assert update[3]["previous_filename"] == made["filename"] and update[3]["filename"] == "Plans/q3.md"


def test_a_content_edit_commits_drops_the_old_content_then_records_as_the_caller(
        client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ws = workspace["id"]
    made = saved(upload(client, workspace, mia, data=b"old"))
    old_key = row(db, made["id"]).storage_key
    edited = saved(client.put(f"/v1/files/{made['id']}/content", headers=mia, json={
        "network": ws, "content": "new", "base_sha256": hashlib.sha256(b"old").hexdigest(),
    }))
    assert edited["sha256"] == hashlib.sha256(b"new").hexdigest()
    record = row(db, made["id"])
    assert record.storage_key != old_key and store.read(record.storage_key) == b"new"
    with pytest.raises(FileNotFoundError):
        store.read(old_key)
    (update,) = [e for e in file_events(db, workspace) if e[0] == "workspace.file.updated"]
    assert update[1] == "human:mia@issue.test"
    stale_save = client.put(f"/v1/files/{made['id']}/content", headers=mia, json={
        "network": ws, "content": "lost", "base_sha256": hashlib.sha256(b"old").hexdigest(),
    })
    assert stale_save.status_code == 409


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------

def test_a_visibility_change_records_no_event_and_keeps_the_public_link(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ben = sign_in(workspace, "ben") | machine(workspace)
    ws = workspace["id"]
    made = saved(upload(client, workspace, mia))
    link = public_link(db, workspace, made["id"])
    hidden = client.patch(f"/v1/files/{made['id']}", headers=ben, json={"network": ws, "visibility": "public"})
    assert hidden.status_code == 404
    shown = saved(client.patch(f"/v1/files/{made['id']}", headers=mia, json={"network": ws, "visibility": "public"}))
    assert (shown["visibility"], shown["effective_visibility"]) == ("public", "public")
    refused = client.patch(f"/v1/files/{made['id']}", headers=ben, json={"network": ws, "visibility": "private"})
    assert (refused.status_code, refused.json()["message"]) == (
        403, "Only the file's owner or an admin can change who sees it")
    saved(client.patch(f"/v1/files/{made['id']}", headers=mia, json={"network": ws, "visibility": "private"}))
    saved(client.patch(f"/v1/files/{made['id']}", headers=mia, json={"network": ws}))
    inherit = client.patch(f"/v1/files/{made['id']}", headers=mia, json={"network": ws, "visibility": "inherit"})
    assert (inherit.status_code, inherit.json()["message"]) == (
        400, "Only files attached to a thread can inherit its visibility")
    assert row(db, made["id"]).visibility == "private"
    assert not link_revoked(db, link)
    assert event_types(db, workspace) == ["workspace.file.uploaded"]


def test_a_grant_to_read_is_not_a_grant_to_change(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ben = sign_in(workspace, "ben") | machine(workspace)
    ws = workspace["id"]
    made = saved(upload(client, workspace, mia))
    create_grant(db, ws, resource_kind="file", resource_id=made["id"], grantee_kind="human",
                 grantee_id="ben@issue.test", rights=["read"], granted_by="mia@issue.test")
    db.commit()
    assert client.get(f"/v1/files/{made['id']}", headers=ben).status_code == 200
    for method, route, body in (
            ("DELETE", f"/v1/files/{made['id']}", None),
            ("PUT", f"/v1/files/{made['id']}/content", {"network": ws, "content": "x"}),
            ("PATCH", f"/v1/files/{made['id']}", {"network": ws, "visibility": "public"})):
        assert client.request(method, route, headers=ben, json=body).status_code == 403, route
    moved = client.post(f"/v1/files/{made['id']}/move", headers=ben, json={"network": ws, "path": "x.md"})
    assert moved.status_code == 403
    assert row(db, made["id"]).status == "active"


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def test_a_reader_lists_and_downloads_its_trashed_files_but_not_their_info(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ben = sign_in(workspace, "ben") | machine(workspace)
    ws = workspace["id"]
    made = saved(upload(client, workspace, mia, data=b"secret"))
    saved(client.post("/v1/files/trash", headers=mia, json={"network": ws, "file_ids": [made["id"]]}))
    listed = saved(client.get(f"/v1/files?network={ws}&status=deleted", headers=mia))
    assert [(f["id"], f["status"]) for f in listed["files"]] == [(made["id"], "deleted")]
    assert listed["storage"] == {"used_bytes": 6, "active_bytes": 0, "trash_bytes": 6, "limit_bytes": None}
    assert saved(client.get(f"/v1/files?network={ws}&status=deleted", headers=ben))["files"] == []
    download = client.get(f"/v1/files/{made['id']}", headers=mia)
    assert (download.status_code, download.content) == (200, b"secret")
    assert client.get(f"/v1/files/{made['id']}", headers=ben).status_code == 403
    assert client.get(f"/v1/files/{made['id']}/info", headers=mia).status_code == 404
    assert client.get(f"/v1/files/{made['id']}/poster", headers=mia).status_code == 404


def test_a_browser_element_downloads_with_the_credential_in_the_query(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    made = saved(upload(client, workspace, mia | machine(workspace), name="p.png", data=b"png", content_type="image/png"))
    bearer = mia["Authorization"].removeprefix("Bearer ")
    got = client.get(f"/v1/files/{made['id']}?token={workspace['token']}&access_token={bearer}")
    assert got.status_code == 200 and got.headers["content-disposition"].startswith("inline;")
    assert client.get(f"/v1/files/{made['id']}?token={workspace['token']}").status_code == 200
    ranged = client.get(f"/v1/files/{made['id']}?token={workspace['token']}", headers={"Range": "bytes=1-"})
    assert (ranged.status_code, ranged.content, ranged.headers["content-range"]) == (206, b"ng", "bytes 1-2/3")


def test_the_query_credential_is_the_readers_and_a_room_scoped_one_is_refused(client, db, workspace, store, sign_in):
    from app.models import Node

    mia = sign_in(workspace, "mia")
    ben = sign_in(workspace, "ben")
    made = saved(upload(client, workspace, mia | machine(workspace), name="p.png", data=b"png", content_type="image/png"))
    url = f"/v1/files/{made['id']}"
    # The machine token alone passes; with it, the person in access_token decides.
    reader = ben["Authorization"].removeprefix("Bearer ")
    assert client.get(f"{url}?token={workspace['token']}&access_token={reader}").status_code == 403
    db.add(Node(workspace_id=workspace["id"], node_key="guest-device", token="scoped-device-token",
                scope_channel=workspace["channel"]["name"], scope_agent="agent-alpha"))
    db.commit()
    for credential in ({"params": {"token": "scoped-device-token"}},
                       {"headers": {"X-Workspace-Token": "scoped-device-token"}}):
        refused = client.get(url, **credential)
        assert (refused.status_code, refused.json()["message"]) == (401, "Invalid workspace credentials")
