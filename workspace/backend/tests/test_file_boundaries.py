"""File routes and their wire contracts with memory Files ports."""

import asyncio
import base64
import hashlib
import json
import time
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest

from app.boundary import conversations, files as boundary, owned_change_recording
from app.business.conversations import ThreadHistory
from app.business.file_publications import LIVE_PREVIEW_TYPE, FilePublications
from app.business.file_writes import FileWrites
from app.business.files import FileReads, FileRejected, PersonReader, RightFact, RoomAudience
from app.business.room_messages import RoomMessageReceipt
from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import Channel, ChannelMember, CloudAgentConfig, EventRecord, Node, User, Workspace, WorkspaceMember, WorkspaceMembership
from app.storage import StoredSizeMismatch
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.fakes.files import (
    File, Held, MemoryAccess, MemoryContent, MemoryDownloads, MemoryEvents, MemoryLinks, MemoryNotes,
    MemoryPlacement, MemoryRecords, MemoryRooms, MemoryTickets, MemoryWork, split,
)
from tests.files_helpers import FILE_LAYOUT
from tests.unit.shared_facts import MemoryAccess as SharedMemoryAccess, room_value

MIA = Held(PersonReader("mia@issue.test", "member"))


@pytest.fixture
def file_http(client, db, sign_in, monkeypatch):
    workspace = Workspace(name="Files wire", require_login=True, password_hash="files-wire-token")
    db.add(workspace)
    db.commit()
    workspace_id = workspace.id
    signed = sign_in({"id": workspace_id}, "mia")
    viewer = sign_in({"id": workspace_id}, "vic", "viewer")
    machine = {"X-Workspace-Token": workspace.password_hash}
    log = []
    access = MemoryAccess(log, credentials={signed["Authorization"]: "member", viewer["Authorization"]: "viewer",
                                             workspace.password_hash: "owner"})
    records = MemoryRecords(log, workspace=workspace_id, access=access)
    content = MemoryContent(log)
    work = MemoryWork(log)
    reads = FileReads(records, content, access, lambda: 4096)
    placement = MemoryPlacement(log)
    downloads, stage_events = MemoryDownloads(log), MemoryEvents(log)
    writes = FileWrites(work, records, content, access, MemoryLinks(log), placement,
                        MemoryNotes(log), downloads, stage_events, lambda: 4096, reads.bot_reader)
    rooms = MemoryRooms(log)
    tickets = MemoryTickets(log, open_workspaces=[workspace_id], roles={"mia@issue.test": "member", "vic@issue.test": "viewer"},
                            access=access)
    room_access = SharedMemoryAccess()
    publications = FilePublications(work, records, content, access, rooms, tickets, split, rooms, room_access)

    @contextmanager
    def scope(_db, opened_workspace):
        assert opened_workspace is None or str(opened_workspace) == workspace_id
        yield

    original = boundary._operations, boundary._writes, boundary._open_scope, boundary._room_folder
    original_publications = boundary._publications
    events = []
    monkeypatch.setattr(boundary, "record_file_change", lambda db, ws, change, token: events.append(change))
    boundary.bind_files(reads, writes, scope, boundary._room_folder)
    boundary.bind_file_publications(publications)
    try:
        yield SimpleNamespace(client=client, workspace=workspace_id, machine=machine, signed=signed, viewer=viewer,
                              records=records.records, access=access, content=content.stored, events=events,
                              placement=placement, rooms=rooms, room_access=room_access, tickets=tickets, opened_content=content, calls=log,
                              work=work, record_port=records, downloads=downloads, stage_events=stage_events)
    finally:
        boundary.bind_files(*original)
        boundary.bind_file_publications(original_publications)


def add_file(world, file_id, name, content_type, data):
    file = File(file_id, name, workspace_id=world.workspace, content_type=content_type, size=len(data),
                visibility="public")
    world.records[file.id] = file
    world.content[file.storage_key] = data
    return file


def test_a_base64_upload_already_commits_when_the_room_write_fails(file_http, db, monkeypatch):
    world = file_http
    db.add(Channel(workspace_id=world.workspace, name="files", visibility="public"))
    db.commit()
    staged = []

    async def refuse_message(message, *_args, **_kwargs):
        assert world.calls.count("commit") == 1
        assert message.payload["content"] == "Q3 chart"
        staged.append(message)
        raise RuntimeError("refused message insert")

    _, direct, direct_scope, schedule = conversations._staging
    monkeypatch.setattr(conversations, "_staging", conversations._staging)
    conversations.bind_message_staging(SimpleNamespace(stage_message=refuse_message), direct, direct_scope, schedule)
    monkeypatch.setattr(world.client._transport, "raise_server_exceptions", False)
    response = world.client.post("/v1/files/base64", headers=world.machine, json={
        "network": world.workspace, "filename": "chart.png", "content_base64": "iVBORw==", "content_type": "image/png",
        "channel_name": "files", "source": "openagents:agent-alpha", "post_to_channel": True, "caption": "Q3 chart",
    })

    assert response.status_code == 500
    assert len(staged) == world.calls.count("commit") == 1
    (file,) = world.records.values()
    assert file.filename.endswith("/chart.png")
    stage = next(call for call in world.calls if isinstance(call, tuple) and call[:2] == ("stage", "workspace.file.uploaded"))
    assert world.calls.index(stage) < world.calls.index("commit")


def test_batch_upload_commits_both_files_before_a_later_receipt_refusal(file_http, monkeypatch):
    world = file_http
    marker = add_file(world, "keep", "Plans/.keep", "text/plain", b"")
    recorded = []

    def record(_db, _workspace, change, token):
        assert world.calls.count("commit") == 1
        assert {file.filename for file in world.records.values()} == {marker.filename, "Plans/a.md", "Plans/b.md"}
        if change.payload["filename"] == "Plans/b.md":
            raise RuntimeError("refused second receipt")
        recorded.append(change.payload["filename"])

    monkeypatch.setattr(boundary, "record_file_change", record)
    monkeypatch.setattr(world.client._transport, "raise_server_exceptions", False)
    response = world.client.post("/v1/files/upload", headers=world.signed | world.machine,
                                 data={"network": world.workspace, "path": "Plans"},
                                 files=[("files", ("a.md", b"a", "text/markdown")),
                                        ("files", ("b.md", b"b", "text/markdown"))])

    assert response.status_code == 500
    assert recorded == ["Plans/a.md"]
    assert {file.filename for file in world.records.values()} == {"Plans/.keep", "Plans/a.md", "Plans/b.md"}


def test_url_upload_maps_the_download_and_the_web_page_refusal(file_http, monkeypatch):
    world = file_http
    changes = []

    def stage(_credential, change):
        changes.append(change)
        return True

    monkeypatch.setattr(world.stage_events, "stage", stage)
    url = "https://example.com/r/plan.pdf"
    world.downloads.answer = b"%PDF-1.7", "application/pdf", "plan.pdf"
    done = world.client.post("/v1/files/from_url", headers=world.machine, json={"network": world.workspace, "url": url})
    assert done.status_code == 200
    (pdf,) = world.records.values()
    (change,) = changes
    assert pdf.content_type == "application/pdf" and world.content[pdf.storage_key] == b"%PDF-1.7"
    assert (change.type, change.source, change.target, change.payload["source_url"]) == (
        "workspace.file.uploaded", "human:user", "core", url,
    )

    world.downloads.answer = FileRejected("invalid", "URL returned a web page, not a downloadable file")
    page = world.client.post("/v1/files/from_url", headers=world.machine,
                             json={"network": world.workspace, "url": "https://example.com/"})
    assert (page.status_code, page.json()["message"]) == (400, "URL returned a web page, not a downloadable file")
    assert list(world.records.values()) == [pdf]


@pytest.mark.parametrize("transport", ["base64", "from_url"])
def test_upload_receipt_keeps_its_own_filename_and_size_during_post(file_http, monkeypatch, transport):
    from app.routers import files

    world = file_http
    original = b"Private file"
    fields = {"network": world.workspace, "source": "openagents:connector", "channel_name": "note",
              "post_to_channel": True}

    async def post(_db, _workspace, record, _caption, _token, *, virtual):
        record.filename, record.size = "moved.md", len(b"Private file, edited by another request")
        return True

    monkeypatch.setattr(files, "_post_attachment_message", post)
    if transport == "from_url":
        world.downloads.answer = original, "text/markdown", "note.md"
        fields["url"] = "https://example.test/file"
    else:
        fields.update(filename="note.md", content_type="text/markdown",
                      content_base64=base64.b64encode(original).decode())
    response = world.client.post(f"/v1/files/{transport}", json=fields, headers=world.machine)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["posted_to_channel"] and data["filename"].endswith("/note.md")
    assert (data["size"], data["content_type"]) == (len(original), "text/markdown")
    stored = world.records[data["id"]]
    assert (stored.filename, stored.size) == ("moved.md", len(b"Private file, edited by another request"))


def test_stale_event_credential_still_returns_one_file_deleted_receipt(file_http):
    world = file_http
    file = add_file(world, "report", "report.md", "text/markdown", b"# Q3")
    file.owner, file.visibility = "human:mia@issue.test", "private"
    world.access.acts["mia@issue.test"] = {file.id}
    world.stage_events.allowed = False
    response = world.client.delete(f"/v1/files/{file.id}",
                                   headers={**world.signed, "X-Workspace-Token": "stale-test-token"})

    assert response.status_code == 200 and response.json()["data"] == {"id": file.id, "status": "deleted"}
    assert "commit" not in world.calls and world.content[file.storage_key] == b"# Q3"


def test_legacy_delete_routes_keep_their_receipts_and_file_entries(file_http, monkeypatch):
    world = file_http
    headers = world.signed | world.machine
    file = add_file(world, "single", "single.md", "text/markdown", b"# Q3")
    keep = add_file(world, "keep", "Old/.keep", "text/plain", b"")
    child = add_file(world, "child", "Old/x.md", "text/markdown", b"x")
    for row in (file, keep, child):
        row.owner = "human:mia@issue.test"
    world.access.acts["mia@issue.test"] = {file.id, child.id, keep.id}
    staged = []

    def accept(_credential, change):
        staged.append(change)
        return True

    monkeypatch.setattr(world.stage_events, "stage", accept)
    deleted = world.client.delete(f"/v1/files/{file.id}", headers=headers)
    assert deleted.json()["data"] == {"id": file.id, "status": "deleted"}
    folder = world.client.delete("/v1/files/folders", headers=headers, params={"network": world.workspace, "path": "Old"})
    assert folder.json()["data"] == {"path": "Old", "deleted": 2}
    assert {(row.status, row.deleted_at, row.trash_id, row.trash_path) for row in (file, keep, child)} == {
        ("deleted", None, None, None),
    }
    assert [(event.type, event.source, event.payload) for event in staged + world.events] == [
        ("workspace.file.deleted", "human:user", {"file_id": file.id, "filename": "single.md"}),
        ("workspace.folder.deleted", "human:user", {"path": "Old", "count": 2}),
    ]
    listed = world.client.get("/v1/files/trash", headers=headers, params={"network": world.workspace}).json()["data"]
    assert sorted((e["kind"], e["path"]) for e in listed["entries"]) == [
        ("file", "Old/.keep"), ("file", "Old/x.md"), ("file", "single.md"),
    ]


def test_multipart_upload_serializes_the_private_report(file_http):
    world = file_http
    world.placement.default = f"people/mia@issue.test/{time.strftime('%Y-%m-%d', time.gmtime())}"
    result = world.client.post("/v1/files", headers=world.signed | world.machine,
                               data={"network": world.workspace},
                               files={"file": ("report.md", b"# Q3", "text/markdown")})
    assert result.status_code == 200
    saved = result.json()["data"]
    assert {key: saved[key] for key in (
        "filename", "uploaded_by", "channel_name", "owner", "visibility", "effective_visibility",
        "can_manage", "size", "content_type",
    )} == {
        "filename": f"{world.placement.default}/report.md",
        "uploaded_by": "human:user", "channel_name": None, "owner": "human:mia@issue.test",
        "visibility": "private", "effective_visibility": "private", "can_manage": True,
        "size": 4, "content_type": "text/markdown",
    }


def test_trashing_a_file_then_an_empty_folder_records_one_change_per_entry(file_http):
    world = file_http
    headers = world.signed | world.machine
    filename = "people/mia@issue.test/lone.md"
    file = add_file(world, "lone", filename, "text/markdown", b"# Q3")
    add_file(world, "keep", "Box/.keep", "text/plain", b"")
    file.owner, file.visibility = "human:mia@issue.test", "private"
    world.access.acts["mia@issue.test"] = {file.id}
    request = {"network": world.workspace}
    url = "/v1/files/trash"
    trashed = world.client.post(url, headers=headers, json={
        **request, "file_ids": [file.id, "missing"], "paths": ["Box", "Nope"],
    }).json()["data"]
    assert [(e["kind"], e["path"], e["file_count"]) for e in trashed["entries"]] == [
        ("file", filename, 1), ("folder", "Box", 0),
    ]
    assert trashed["not_found"] == ["missing", "Nope"]
    assert (file.status, file.trash_path) == ("deleted", filename) and file.deleted_at is not None
    restored = world.client.post(url + "/restore", headers=headers, json={**request, "all": True})
    assert restored.json()["data"]["restored_count"] == 1
    kinds = [(event.type, event.payload.get("count")) for event in world.events]
    assert kinds[:2] == [("workspace.file.deleted", None), ("workspace.folder.deleted", 1)]
    assert sorted(kinds[2:]) == [("workspace.file.restored", 0), ("workspace.file.restored", 1)]


def test_room_post_passes_attachment_urls_without_credentials_to_the_driving_port(file_http, db, monkeypatch):
    world = file_http
    db.add(Channel(workspace_id=world.workspace, name="files", visibility="public"))
    db.commit()
    seen = []

    async def post_message(message, _key):
        seen.append(message.payload)
        return RoomMessageReceipt(message)

    monkeypatch.setattr(conversations, "_room_posts", conversations._room_posts)
    conversations.bind_room_messages(SimpleNamespace(post_message=post_message), lambda *_args, **_kwargs: nullcontext())
    file_url = "http://api.test/v1/files/notes"
    response = world.client.post("/v1/events", headers=world.machine, json={
        "type": "workspace.message.posted", "source": "human:user1", "target": "channel/files", "network": world.workspace,
        "payload": {"content": "see file", "attachments": [{
            "fileId": "notes", "filename": "notes.txt", "contentType": "text/plain",
            "url": file_url + "?token=files-wire-token&access_token=person-session",
        }]},
    })

    assert response.status_code == 200
    (payload,) = seen
    assert payload["attachments"][0]["url"] == file_url
    assert "person-session" not in str(payload) and "files-wire-token" not in str(payload)


def test_file_download_wire_streams_video_ranges_and_only_compresses_full_text(file_http):
    world = file_http
    data = bytes(range(256)) * 4096
    video = add_file(world, "clip", "clip.mp4", "video/mp4", data)
    video.visibility, video.owner = "private", "human:mia@issue.test"
    url = f"/v1/files/{video.id}"
    compressed = {**world.signed, "Accept-Encoding": "gzip"}
    part = world.client.get(url, headers={**compressed, "Range": "bytes=-7"})
    assert (part.status_code, part.content) == (206, data[-7:])
    assert part.headers["content-range"] == "bytes 1048569-1048575/1048576"
    assert part.headers["content-length"] == "7" and part.headers["accept-ranges"] == "bytes"
    assert part.headers["content-type"] == "video/mp4" and part.headers["x-content-type-options"] == "nosniff"
    assert part.headers["content-disposition"].startswith("attachment;") and "content-encoding" not in part.headers
    assert ("open", video.id, (len(data) - 7, len(data) - 1)) in world.calls
    stale = world.client.get(url, headers={**compressed, "Range": "bytes=0-1", "If-Range": '"stale"'})
    assert stale.status_code == 200 and stale.content == data and "content-encoding" not in stale.headers
    assert world.client.get(url, headers=compressed).content == data
    assert ("open", video.id, None) in world.calls and ("load", video.id) not in world.calls

    world.calls.clear()
    unsatisfiable = {"Range": "bytes=9999999-"}
    refused = world.client.get(url, headers={**world.signed, **unsatisfiable})
    assert refused.status_code == 416 and refused.headers["content-range"] == "bytes */1048576"
    for headers in ({}, world.viewer):
        denied = world.client.get(url, headers={**headers, **unsatisfiable})
        assert denied.status_code in {401, 403} and "content-range" not in denied.headers
    assert not {"open", "load"} & {call[0] for call in world.calls if isinstance(call, tuple)}

    video.content_type, video.filename = "text/markdown", "report.md"
    assert world.client.get(url, headers=compressed).headers["content-encoding"] == "gzip"
    text_range = world.client.get(url, headers={**compressed, "Range": "bytes=0-2047"})
    assert (text_range.status_code, text_range.content) == (206, data[:2048])
    assert "content-encoding" not in text_range.headers


def test_opaque_video_download_uses_filename_for_mime(file_http):
    world = file_http
    video = add_file(world, "clip", "clip.mp4", "application/octet-stream", b"abc")
    response = world.client.get(f"/v1/files/{video.id}", headers={**world.signed, "Range": "bytes=0-1"})

    assert response.status_code == 206 and response.headers["content-type"] == "video/mp4"
    assert response.headers["content-disposition"].startswith("attachment;")


def test_file_download_closes_stream_when_client_disconnects(file_http, monkeypatch):
    world = file_http
    data = bytes(range(256)) * 4096
    video = add_file(world, "clip", "clip.mp4", "video/mp4", data)
    body = BytesIO(data)
    monkeypatch.setattr(world.opened_content, "open", lambda _file, _span: body)

    async def run():
        delivered = asyncio.Event()

        async def receive():
            await delivered.wait()
            return {"type": "http.disconnect"}

        async def send(event):
            if event["type"] == "http.response.start":
                assert event["status"] == 206
            elif event.get("body"):
                assert len(event["body"]) < len(data)
                delivered.set()
                await asyncio.Event().wait()

        headers = [(key.lower().encode(), value.encode()) for key, value in world.signed.items()]
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "method": "GET", "scheme": "http", "http_version": "1.1", "server": ("testserver", 80),
                 "client": ("test", 123), "root_path": "", "path": f"/v1/files/{video.id}", "query_string": b"",
                 "headers": [*headers, (b"range", b"bytes=0-")]}
        await asyncio.wait_for(world.client.app(scope, receive, send), 5)
        assert delivered.is_set()

    asyncio.run(run())
    assert body.closed


@pytest.mark.parametrize("value", ["bytes=8-2", "bytes=abc"])
def test_video_download_returns_full_bytes_when_range_is_ignored(file_http, value):
    world = file_http
    data = bytes(range(256)) * 4096
    video = add_file(world, "clip", "clip.mp4", "video/mp4", data)
    response = world.client.get(f"/v1/files/{video.id}", headers={**world.signed, "Range": value})

    assert (response.status_code, response.content) == (200, data)


def test_video_download_refuses_an_empty_suffix_without_opening_storage(file_http):
    world = file_http
    data = bytes(range(256)) * 4096
    video = add_file(world, "clip", "clip.mp4", "video/mp4", data)
    response = world.client.get(f"/v1/files/{video.id}", headers={**world.signed, "Range": "bytes=-0"})

    assert response.status_code == 416 and response.headers["content-range"] == f"bytes */{len(data)}"
    assert not {"open", "load"} & {call[0] for call in world.calls if isinstance(call, tuple)}


def test_file_download_wire_serves_html_as_attachment_and_maps_an_inconsistent_object(file_http, monkeypatch):
    world = file_http
    file = add_file(world, "document", "document.html", "text/html", b"<p>hello</p>")
    url = f"/v1/files/{file.id}"
    headers = {**world.signed, "Range": "bytes=0-1"}
    served = world.client.get(url, headers=headers)
    assert (served.status_code, served.content) == (206, b"<p")
    assert served.headers["content-type"].startswith("text/html")
    assert served.headers["content-disposition"].startswith("attachment;")

    def shorter(*_):
        raise StoredSizeMismatch("Stored content was shorter than the record")

    monkeypatch.setattr(world.opened_content, "open", shorter)
    refused = world.client.get(url, headers=headers)
    assert (refused.status_code, refused.json()) == (
        500, {"code": 500, "message": "Stored file size does not match its record", "data": None},
    )


def test_file_download_uses_the_query_readers_credential_and_refuses_a_scoped_connection(file_http, db):
    world = file_http
    private = add_file(world, "photo", "mine.png", "image/png", b"png")
    private.owner, private.visibility = "human:mia@issue.test", "private"
    url = f"/v1/files/{private.id}"
    token = world.machine["X-Workspace-Token"]
    owner = world.signed["Authorization"].removeprefix("Bearer ")
    nonowner = world.viewer["Authorization"].removeprefix("Bearer ")
    direct = world.client.get(url, params={"token": token, "access_token": owner})
    assert direct.status_code == 200 and direct.content == b"png"
    assert direct.headers["content-disposition"].startswith("inline;")
    assert world.client.get(url, params={"token": token}).status_code == 200
    trailing = world.client.get(url, params={"token": token}, headers={"Range": "bytes=1-"})
    assert (trailing.status_code, trailing.content, trailing.headers["content-range"]) == (206, b"ng", "bytes 1-2/3")
    assert world.client.get(url, params={"token": token, "access_token": nonowner}).status_code == 403

    db.add(Node(workspace_id=world.workspace, node_key="scoped-files", token="scoped-files-token",
                scope_channel="invite-room", scope_agent="only-agent"))
    db.commit()
    for credential in ({"params": {"token": "scoped-files-token"}},
                       {"headers": {"X-Workspace-Token": "scoped-files-token"}}):
        refused = world.client.get(url, **credential)
        assert (refused.status_code, refused.json()) == (
            401, {"code": 401, "message": "Invalid workspace credentials", "data": None},
        )


def test_file_info_wire_uses_access_metadata_and_only_download_reaches_trashed_bytes(file_http):
    world = file_http
    note = add_file(world, "draft", "draft.md", "text/markdown", b"secret")
    note.owner, note.visibility = "human:mia@issue.test", "private"
    url = f"/v1/files/{note.id}"
    info = world.client.get(url + "/info", headers=world.signed)
    assert info.status_code == 200
    assert info.json()["data"] == {
        "id": "draft", "filename": "draft.md", "size": 6, "content_type": "text/markdown",
        "uploaded_by": None, "channel_name": None, "created_at": None, "owner": "human:mia@issue.test",
        "owner_label": "mia@issue.test", "visibility": "private", "effective_visibility": "private", "can_manage": True,
    }
    denied = world.client.get(url + "/info", headers=world.viewer)
    assert (denied.status_code, denied.json()["message"]) == (403, "No access to this file")
    note.status = "deleted"
    owner = world.client.get(url, headers=world.signed)
    assert (owner.status_code, owner.content) == (200, b"secret")
    assert world.client.get(url, headers=world.viewer).status_code == 403
    for view in ("/info", "/poster"):
        hidden = world.client.get(url + view, headers=world.signed)
        assert hidden.status_code == 404
    params = {"network": world.workspace, "status": "deleted"}
    listed = world.client.get("/v1/files", headers=world.signed, params=params).json()["data"]
    assert [(row["id"], row["status"]) for row in listed["files"]] == [("draft", "deleted")]
    assert listed["storage"] == {"used_bytes": 6, "active_bytes": 0, "trash_bytes": 6, "limit_bytes": None}
    assert world.client.get("/v1/files", headers=world.viewer, params=params).json()["data"]["files"] == []


@pytest.mark.parametrize("suffix, before, after", [
    ("/info", "public", "private"), ("", "public", "private"),
    ("/poster", "public", "deleted"), ("", "private", "public"),
])
def test_file_route_keeps_the_record_it_loaded_before_access(file_http, sign_in, monkeypatch, suffix, before, after):
    world = file_http
    file = add_file(world, "file", "Shared/plan.md", "text/markdown", b"plan")
    file.owner, file.visibility = "human:mia@issue.test", before
    original = world.record_port.by_id

    def locate(id_):
        located = original(id_)
        world.records[id_] = (replace(located, status="deleted") if after == "deleted"
                              else replace(located, visibility=after))
        return located

    monkeypatch.setattr(world.record_port, "by_id", locate)
    headers = world.signed if after == "deleted" else sign_in({"id": world.workspace}, "ben")
    response = world.client.get(f"/v1/files/{file.id}{suffix}", headers=headers | world.machine)

    if before == "private":
        assert response.status_code == 403
        assert response.json()["message"] == "No access to this file"
    elif suffix == "/info":
        assert response.status_code == 200
        assert response.json()["data"]["effective_visibility"] == "public"
    elif suffix == "/poster":
        assert (response.status_code, response.json()["data"]) == (200, {"image": None})
    else:
        assert (response.status_code, response.content) == (200, b"plan")


def test_file_poster_wire_skips_inaccessible_and_nonvideo_records_and_reports_busy(file_http, monkeypatch):
    from app.services.video_poster import PosterBusy

    world = file_http
    poster = world.opened_content
    poster.poster_result = "image from store"
    video = add_file(world, "clip", "clip.mp4", "video/mp4", b"video")
    video.owner, video.visibility = "human:mia@issue.test", "private"
    text = add_file(world, "plain", "note.txt", "text/plain", b"note")
    world.access.user_ids["mia@issue.test"] = "owner-id"
    assert world.client.get(f"/v1/files/{video.id}/poster", headers=world.viewer).status_code == 403
    absent = world.client.get(f"/v1/files/{text.id}/poster", headers=world.signed)
    assert absent.json() == {"code": 0, "message": "ok", "data": {"image": None}}
    assert not any(call[0] == "poster" for call in world.calls if isinstance(call, tuple))

    shown = world.client.get(f"/v1/files/{video.id}/poster", headers=world.signed | world.machine)
    assert shown.json() == {"code": 0, "message": "ok", "data": {"image": "image from store"}}
    assert ("poster", video.id, video.storage_key, video.size, ("user", "owner-id")) in world.calls

    def busy(*_):
        raise PosterBusy()

    monkeypatch.setattr(poster, "poster", busy)
    refused = world.client.get(f"/v1/files/{video.id}/poster", headers=world.signed)
    assert (refused.status_code, refused.headers["Retry-After"], refused.json()) == (
        429, "1", {"code": 429, "message": "Poster worker busy", "data": None},
    )


def test_poster_refuses_a_credential_from_another_workspace(file_http, db):
    world = file_http
    foreign = Workspace(name="Other", require_login=True, password_hash="foreign-poster-token")
    db.add(foreign)
    db.commit()
    video = add_file(world, "clip", "foreign.mp4", "video/mp4", b"video")
    video.workspace_id = foreign.id

    response = world.client.get(f"/v1/files/{video.id}/poster", headers=world.machine)

    assert response.status_code == 401
    assert not any(call[0] == "poster" for call in world.calls if isinstance(call, tuple))


@pytest.mark.parametrize("connection", [False, True], ids=["workspace", "node"])
def test_poster_busy_slot_ignores_the_agent_name_header(file_http, db, monkeypatch, connection):
    from app.services.video_poster import PosterBusy

    world = file_http
    video = add_file(world, "clip", "shared.mp4", "video/mp4", b"video")
    headers = world.machine
    expected = ("workspace", world.workspace)
    if connection:
        node = Node(workspace_id=world.workspace, node_key="one", token="fixture-device")
        db.add(node)
        db.commit()
        world.access.connections[node.token] = node.id
        headers, expected = {"X-Workspace-Token": node.token}, ("node", node.id)

    seen = []

    def busy(_file, _key, _size, requester):
        seen.append(requester)
        raise PosterBusy()

    monkeypatch.setattr(world.opened_content, "poster", busy)
    for label in ({}, {"X-Agent-Name": "agent-alpha"}):
        response = world.client.get(f"/v1/files/{video.id}/poster", headers=headers | label)
        assert response.status_code == 429 and response.headers["Retry-After"] == "1"
    assert seen == [expected, expected]


@pytest.fixture
def readable_file_layout(file_http):
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for i, (name, owner, visibility) in enumerate(FILE_LAYOUT):
        record = add_file(file_http, name, name, "text/markdown", b"abc")
        record.owner, record.visibility = owner, visibility
        record.created_at = start + timedelta(minutes=i)
    file_http.access.reads["mia@issue.test"] = {"Reports/deep/q4.md"}
    return file_http


def test_list_storage_is_unfiltered_and_only_appears_on_the_first_page(file_http):
    world = file_http
    url = "/v1/files"
    params = {"network": world.workspace}
    empty = world.client.get(url, headers=world.machine, params=params)
    assert empty.status_code == 200, empty.text
    assert empty.json()["data"]["storage"]["used_bytes"] == 0
    visible = add_file(world, "one", "a.txt", "text/plain", b"a" * 120)
    visible.channel_name = "channel-a"
    private = add_file(world, "private", "private.txt", "text/plain", b"p" * 300)
    private.owner, private.visibility = "human:someone@example.com", "private"
    add_file(world, "deleted", "deleted.txt", "text/plain", b"x" * 80).status = "deleted"
    first = world.client.get(url, headers=world.machine, params={**params, "channel_name": "channel-a", "limit": 1})
    assert first.status_code == 200, first.text
    assert first.json()["data"] == {"total": 1, "storage": {
        "used_bytes": 500, "active_bytes": 420, "trash_bytes": 80, "limit_bytes": None,
    }, "files": [{
        "id": visible.id, "filename": "a.txt", "content_type": "text/plain", "size": 120, "uploaded_by": None,
        "channel_name": "channel-a", "status": "active", "created_at": None, "owner": None, "owner_label": None,
        "visibility": "public", "effective_visibility": "public", "can_manage": True,
    }]}
    later = world.client.get(url, headers=world.machine, params={**params, "offset": 1})
    assert later.status_code == 200, later.text
    assert "storage" not in later.json()["data"]
    denied = world.client.get(url, headers={"X-Workspace-Token": "wrong-token"}, params=params)
    assert denied.status_code == 401
    assert denied.json() == {"code": 401, "message": "Invalid workspace credentials", "data": None}


def test_browse_reads_folder_paths_kind_filter_and_continuation_on_the_wire(file_http):
    world = file_http
    for key, name, kind in (
        ("report", "docs/report.pdf", "application/pdf"),
        ("notes", "docs/notes.md", "text/markdown"),
        ("data", "docs/deep/data.csv", "text/csv"),
        ("literal", "logs/100%_done.txt", "text/plain"),
        ("wildcard", "logs/100XYdone.txt", "text/plain"),
    ):
        add_file(world, key, name, kind, b"x")
    url = "/v1/files/browse"
    root = {"network": world.workspace, "recursive": "true"}

    def browse(**params):
        response = world.client.get(url, headers=world.machine, params={**root, **params})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    deep = {"name": "deep", "path": "docs/deep", "relative_path": "deep", "depth": 0,
            "file_count": 1, "folder_count": 0, "total_count": 1}
    assert browse(path="docs")["folders"] == [deep]
    folders = {folder["path"]: folder for folder in browse()["folders"]}
    assert folders["docs/deep"] == {**deep, "relative_path": "docs/deep", "depth": 1}
    first = browse(path="docs", type="documents", limit=1)
    assert first == {
        "path": "docs", "recursive": True, "folders": [deep], "folder_total": 1,
        "total": 2, "scope_total": 3, "type_counts": {"documents": 2, "sheets": 1}, "limit": 1, "offset": 0,
        "files": [{
            "id": "notes", "filename": "docs/notes.md", "relative_name": "notes.md", "name": "notes.md",
            "content_type": "text/markdown", "size": 1, "uploaded_by": None, "channel_name": None,
            "status": "active", "created_at": None, "kind": "markdown", "type_group": "documents",
            "owner": None, "owner_label": None, "visibility": "public", "effective_visibility": "public",
            "can_manage": True,
        }],
    }
    later = browse(path="docs", type="documents", limit=1, offset=1)
    assert (later["total"], later["offset"], [file["id"] for file in later["files"]]) == (2, 1, ["report"])
    assert [file["name"] for file in browse(q="100%_")["files"]] == ["100%_done.txt"]


def test_browse_wire_forwards_include_and_explicit_sort_direction(file_http, monkeypatch):
    queries = []
    browse = boundary._operations.browse

    def record_query(reader, query):
        queries.append(query)
        return browse(reader, query)

    monkeypatch.setattr(boundary._operations, "browse", record_query)
    for parameters in ({"include": "files"}, {"recursive": "true", "sort": "size", "order": "asc"}):
        response = file_http.client.get("/v1/files/browse", headers=file_http.machine,
                                        params={"network": file_http.workspace, **parameters})
        assert response.status_code == 200
    files, sorted_files = queries
    assert files.include == "files"
    assert (sorted_files.sort, sorted_files.order) == ("size", "asc")


def test_flat_listing_defaults_to_50_and_browse_accepts_500(file_http):
    for i in range(60):
        add_file(file_http, str(i), f"bulk/file-{i:03d}.txt", "text/plain", b"0123456789")
    params = {"network": file_http.workspace}
    flat = file_http.client.get("/v1/files", headers=file_http.machine, params=params)
    browsed = file_http.client.get("/v1/files/browse", headers=file_http.machine,
                                   params={**params, "path": "bulk", "limit": 500})

    assert len(flat.json()["data"]["files"]) == 50
    assert browsed.status_code == 200
    assert browsed.json()["data"]["limit"] == 500


def test_list_pages_project_the_selected_reader_and_status(readable_file_layout):
    world = readable_file_layout
    url = "/v1/files"
    params = {"network": world.workspace}
    pages = [world.client.get(url, headers=world.signed, params={**params, "limit": 2, "offset": offset})
             for offset in (0, 2, 4)]
    assert [page.status_code for page in pages] == [200, 200, 200]
    data = [page.json()["data"] for page in pages]
    assert [page["total"] for page in data] == [5, 5, 5]
    assert [[row["id"] for row in page["files"]] for page in data] == [
        ["notes.md", "Reports/deep/.keep"], ["Reports/deep/q4.md", "Reports/q3.md"], ["Reports/q1.md"],
    ]
    assert data[0]["storage"]["active_bytes"] == 3 * len(FILE_LAYOUT)
    assert "storage" not in data[1]
    all_files = world.client.get(url, headers=world.machine, params={**params, "limit": 200})
    assert all_files.status_code == 200 and all_files.json()["data"]["total"] == len(FILE_LAYOUT)

    for name in ("Reports/q3.md", "ben.md"):
        world.records[name].status = "deleted"
    deleted = world.client.get(url, headers=world.signed, params={**params, "status": "deleted"})
    assert deleted.status_code == 200
    page = deleted.json()["data"]
    assert (page["total"], [row["id"] for row in page["files"]]) == (1, ["Reports/q3.md"])


def test_browse_credential_and_query_refusals(file_http):
    world = file_http
    url = "/v1/files/browse"
    params = {"network": world.workspace}
    denied = world.client.get(url, params=params)
    assert denied.status_code == 401
    assert denied.json() == {"code": 401, "message": "Invalid workspace credentials", "data": None}
    for invalid in ({"path": "../etc"}, {"include": "everything"}, {"type": "spreadsheets"}, {"sort": "colour"}):
        response = world.client.get(url, headers=world.machine, params={**params, **invalid})
        assert response.status_code == 400 and response.json()["code"] == 400


@pytest.fixture
def signed_file_layout(file_http):
    world = file_http
    for name, owner, visibility in FILE_LAYOUT:
        file = add_file(world, name, name, "text/markdown", b"text")
        file.owner, file.visibility = owner, visibility
    world.access.reads["mia@issue.test"] = {"Reports/deep/q4.md"}
    return world


def test_browse_counts_only_the_signed_readers_files(signed_file_layout):
    world = signed_file_layout

    def browse(**params):
        response = world.client.get("/v1/files/browse", headers=world.signed,
                                    params={"network": world.workspace, **params})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    top = browse()
    assert [(f["path"], f["file_count"], f["folder_count"], f["total_count"]) for f in top["folders"]] == [
        ("Reports", 2, 1, 3),
    ]
    assert ([f["id"] for f in top["files"]], top["total"]) == (["notes.md"], 1)
    reports = browse(path="Reports", limit=1)
    assert [(f["path"], f["file_count"]) for f in reports["folders"]] == [("Reports/deep", 1)]
    assert ([f["id"] for f in reports["files"]], reports["total"]) == (["Reports/q1.md"], 2)


def test_trash_lists_only_the_signed_readers_files(signed_file_layout):
    world = signed_file_layout
    for name in ("Reports/q3.md", "ben.md"):
        world.records[name].status = "deleted"
    response = world.client.get("/v1/files/trash", headers=world.signed, params={"network": world.workspace})

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert [entry["trash_id"] for entry in data["entries"]] == ["Reports/q3.md"]
    assert (data["total"], data["file_total"]) == (1, 1)


def test_trash_routes_serialize_entries_totals_and_id_or_all_actions(file_http):
    world = file_http
    url = "/v1/files/trash"
    params = {"network": world.workspace}

    def post(path="", **body):
        response = world.client.post(url + path, headers=world.machine, json={**params, **body})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    def listed():
        response = world.client.get(url, headers=world.machine, params=params)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    assert listed() == {"entries": [], "total": 0, "file_total": 0, "size_total": 0, "limit": 100, "offset": 0}
    add_file(world, "top", "top.txt", "text/plain", b"top")
    for name in ("docs/report.pdf", "docs/notes.md", "docs/deep/data.csv"):
        add_file(world, name, name, "text/plain", b"doc")
    removed = post(file_ids=["top", "gone"], paths=["docs"])
    assert (removed["trashed_count"], removed["not_found"]) == (4, ["gone"])
    entries = {entry["kind"]: entry for entry in removed["entries"]}
    assert (entries["file"]["path"], entries["file"]["file_count"]) == ("top.txt", 1)
    assert (entries["folder"]["path"], entries["folder"]["file_count"]) == ("docs", 3)
    trash = listed()
    assert (trash["total"], trash["file_total"]) == (2, 4)
    folder = next(entry for entry in trash["entries"] if entry["kind"] == "folder")
    assert [file["filename"] for file in folder["files"]] == ["docs/deep/data.csv", "docs/notes.md", "docs/report.pdf"]
    restored = post("/restore", trash_ids=[entries["file"]["trash_id"]])
    assert restored["restored_count"] == 1 and restored["not_found"] == []
    assert post("/restore", all=True)["restored_count"] == 3
    assert listed()["total"] == 0
    post(paths=["docs"], file_ids=["top"])
    assert post("/purge", trash_ids=["nope"]) == {
        "purged_count": 0, "entry_count": 0, "storage_errors": 0, "not_found": ["nope"],
    }
    assert post("/purge", all=True) == {"purged_count": 4, "entry_count": 2, "storage_errors": 0, "not_found": []}
    assert listed()["total"] == 0


def test_trash_routes_refuse_missing_credentials_and_missing_targets(file_http):
    world = file_http
    url = "/v1/files/trash"
    body = {"network": world.workspace}
    cannot_list = world.client.get(url, params=body)
    assert cannot_list.status_code == 401
    for path, target, message in (
        ("", {"paths": ["docs"]}, "Nothing to delete: pass file_ids or paths"),
        ("/restore", {"all": True}, "Pass trash_ids or all=true"),
        ("/purge", {"all": True}, "Pass trash_ids or all=true"),
    ):
        no_credential = world.client.post(url + path, json={**body, **target})
        assert no_credential.status_code == 401 and no_credential.json()["code"] == 401
        no_target = world.client.post(url + path, headers=world.machine, json=body)
        assert no_target.status_code == 400
        assert no_target.json() == {"code": 400, "message": message, "data": None}


def test_folder_create_rename_and_delete_map_paths_and_counts(file_http):
    world = file_http
    url = "/v1/files/folders"
    params = {"network": world.workspace}
    made = world.client.post(url, headers=world.machine, json={**params, "path": "mine"})
    assert made.status_code == 200, made.text
    assert made.json()["data"]["path"] == "mine"
    row = add_file(world, "mine", "mine/secret.txt", "text/plain", b"x")
    row.owner, row.visibility = "human:mia@issue.test", "private"
    world.access.acts["mia@issue.test"] = {row.id}
    renamed = world.client.patch(url, headers=world.signed, json={**params, "path": "mine", "new_path": "ours"})
    assert renamed.status_code == 200, renamed.text
    assert row.filename == "ours/secret.txt"
    deleted = world.client.delete(url, headers=world.signed, params={**params, "path": "ours"})
    assert deleted.status_code == 200, deleted.text
    assert row.status == "deleted"
    assert len(world.events) == 3


def test_folder_create_and_rename_record_the_committed_paths(file_http):
    world = file_http
    headers = world.signed | world.machine
    params = {"network": world.workspace}
    url = "/v1/files/folders"
    assert world.client.post(url, headers=headers, json={**params, "path": "Plans"}).status_code == 200
    (marker,) = world.records.values()
    assert (marker.filename, marker.visibility, marker.owner, marker.uploaded_by, marker.size) == (
        "Plans/.keep", "public", "human:mia@issue.test", "human:user", 0,
    )
    again = world.client.post(url, headers=headers, json={**params, "path": "Plans"})
    assert (again.status_code, again.json()["message"]) == (400, 'Folder "Plans" already exists')
    renamed = world.client.patch(url, headers=headers, json={**params, "path": "Plans", "new_path": "Archive/Plans"})
    assert renamed.json()["data"] == {"path": "Archive/Plans", "updated": 1}
    cyclic = world.client.patch(url, headers=headers, json={**params, "path": "Archive", "new_path": "Archive/Inner"})
    assert cyclic.status_code == 400
    assert [(event.type, event.source, event.target, event.payload) for event in world.events] == [
        ("workspace.folder.created", "human:user", "core", {"path": "Plans"}),
        ("workspace.folder.renamed", "human:user", "core", {"path": "Plans", "new_path": "Archive/Plans", "count": 1}),
    ]


def test_folder_and_trash_writes_map_private_and_read_only_refusals(file_http):
    world = file_http
    home = "/v1/files/folders"
    request = {"network": world.workspace}
    hidden = add_file(world, "secret", "mine/secret.txt", "text/plain", b"abc")
    hidden.visibility = "private"
    assert world.client.patch(home, headers=world.viewer,
                              json={**request, "path": "mine", "new_path": "taken"}).status_code == 404
    assert world.client.delete(home, headers=world.viewer, params={**request, "path": "mine"}).status_code == 404
    world.access.reads["vic@issue.test"] = {hidden.id}
    assert world.client.patch(home, headers=world.viewer,
                              json={**request, "path": "mine", "new_path": "taken"}).status_code == 403
    assert world.client.delete(home, headers=world.viewer, params={**request, "path": "mine"}).status_code == 403
    denied = world.client.post("/v1/files/trash", headers=world.viewer, json={**request, "file_ids": [hidden.id]})
    assert (denied.status_code, denied.json()["code"]) == (403, 403)
    assert hidden.status == "active" and hidden.filename == "mine/secret.txt"

    hidden.status, hidden.trash_id = "deleted", "target"
    for action in ("restore", "purge"):
        denied = world.client.post(f"/v1/files/trash/{action}", headers=world.viewer,
                                   json={**request, "trash_ids": ["target"]})
        assert (denied.status_code, denied.json()["code"]) == (403, 403)
        assert hidden.status == "deleted" and "secret" in world.records


@pytest.mark.parametrize("method, route, path, field_kind, fields", [
    ("POST", "/trash/restore", "pub.txt", "json", {"trash_ids": ["entry"]}),
    ("POST", "/trash/purge", "pub.txt", "json", {"trash_ids": ["entry"]}),
    ("PATCH", "/folders", "pub/one.txt", "json", {"path": "pub", "new_path": "shared"}),
    ("DELETE", "/folders", "pub/one.txt", "params", {"path": "pub"}),
    ("POST", "/upload", "docs/a.txt", "data", {"path": "docs", "on_conflict": "replace"}),
])
def test_signed_viewer_can_use_public_file_mutation_routes(file_http, method, route, path, field_kind, fields):
    world = file_http
    public = add_file(world, "public", path, "text/plain", b"old")
    world.access.acts["vic@issue.test"] = {public.id}
    request = {field_kind: {"network": world.workspace, **fields}}
    if "trash_ids" in fields:
        public.status, public.trash_id = "deleted", "entry"
    if route == "/upload":
        request["files"] = [("files", ("a.txt", b"new", "text/plain"))]

    result = world.client.request(method, f"/v1/files{route}", headers=world.viewer, **request)
    assert result.status_code == 200, result.text


def test_a_signed_viewer_may_write_an_owned_file_but_not_move_it(file_http):
    world = file_http
    headers = world.viewer | world.machine
    params = {"network": world.workspace}
    url = "/v1/files"
    upload = world.client.post(url, headers=headers, data=params,
                               files={"file": ("draft.md", b"# Q3", "text/markdown")})
    assert upload.status_code == 200
    file = world.records[upload.json()["data"]["id"]]
    assert file.owner == "human:vic@issue.test"
    world.access.acts["vic@issue.test"] = {file.id}
    base = f"{url}/{file.id}"
    assert world.client.post(url + "/folders", headers=headers, json={**params, "path": "Plans"}).status_code == 200
    batch = world.client.post(url + "/upload", headers=headers, data={**params, "path": "Plans"},
                              files={"files": ("a.md", b"a", "text/markdown")})
    assert batch.json()["data"]["uploaded_count"] == 1
    world.access.acts["vic@issue.test"].add(batch.json()["data"]["files"][0]["id"])
    edit = world.client.put(base + "/content", headers=headers, json={**params, "content": "v2"})
    assert edit.status_code == 200
    assert world.client.patch(base, headers=headers, json={**params, "visibility": "public"}).status_code == 200
    move = world.client.post(base + "/move", headers=headers, json={**params, "path": "Plans/draft.md"})
    assert (move.status_code, move.json()["message"]) == (403, "Only workspace members can move files")
    assert world.client.patch(url + "/folders", headers=headers,
                              json={**params, "path": "Plans", "new_path": "Later"}).status_code == 200
    trash = url + "/trash"
    removed = world.client.post(trash, headers=headers, json={**params, "file_ids": [file.id]})
    entry = removed.json()["data"]["entries"][0]["trash_id"]
    assert world.client.post(trash + "/restore", headers=headers,
                             json={**params, "trash_ids": [entry]}).status_code == 200
    removed = world.client.post(trash, headers=headers, json={**params, "file_ids": [file.id]})
    entry = removed.json()["data"]["entries"][0]["trash_id"]
    purged = world.client.post(trash + "/purge", headers=headers, json={**params, "trash_ids": [entry]})
    assert purged.json()["data"]["purged_count"] == 1 and file.id not in world.records


def test_single_file_delete_and_visibility_refuse_read_only_while_accepting_owner(file_http, sign_in):
    world = file_http
    row = add_file(world, "mine", "a.md", "text/markdown", b"one")
    row.owner, row.visibility = "human:mia@issue.test", "private"
    world.access.acts["mia@issue.test"] = {row.id}
    base = f"/v1/files/{row.id}"
    body = {"network": world.workspace, "visibility": "public"}
    member = sign_in({"id": world.workspace}, "olga")
    for reader, headers in (("olga@issue.test", member), ("vic@issue.test", world.viewer)):
        for can_read, status in ((False, 404), (True, 403)):
            if can_read:
                world.access.reads[reader] = {row.id}
            downloaded = world.client.get(base, headers=headers)
            assert downloaded.status_code == (200 if can_read else 403)
            if can_read:
                assert downloaded.content == b"one"
            refused_share = world.client.patch(base, headers=headers, json=body)
            assert (refused_share.status_code, refused_share.json()["code"]) == (status, status)
            if can_read:
                assert refused_share.json()["message"] == "Only the file's owner or an admin can change who sees it"
            refused_delete = world.client.delete(base, headers=headers)
            assert (refused_delete.status_code, refused_delete.json()["code"]) == (status, status)
            refused_edit = world.client.put(base + "/content", headers=headers,
                                            json={"network": world.workspace, "content": "# new"})
            assert (refused_edit.status_code, refused_edit.json()["code"]) == (status, status)
            assert (row.status, row.visibility) == ("active", "private")

    shared = world.client.patch(base, headers=world.signed, json=body)
    assert shared.status_code == 200, shared.text
    assert (shared.json()["data"]["visibility"], shared.json()["data"]["effective_visibility"]) == ("public", "public")
    deleted = world.client.delete(base, headers=world.signed)
    assert deleted.status_code == 200, deleted.text
    assert row.status == "deleted"


def test_move_file_serializes_previous_name_and_reports_a_move_in_place(file_http):
    world = file_http
    quote = add_file(world, "quote", "Inbox/quote.pdf", "application/pdf", b"quote")
    quote.owner = "human:mia@issue.test"
    world.access.acts["mia@issue.test"] = {quote.id}
    url = f"/v1/files/{quote.id}/move"
    body = {"network": world.workspace, "path": "Inbox/quote-v2.pdf"}
    response = world.client.post(url, headers=world.signed, json=body)
    assert response.status_code == 200, response.text
    assert response.json() == {"code": 0, "message": "ok", "data": {
        "id": quote.id, "filename": "Inbox/quote-v2.pdf", "previous_filename": "Inbox/quote.pdf",
        "content_type": "application/pdf", "size": 5, "owner": "human:mia@issue.test", "owner_label": "mia@issue.test",
        "visibility": "public", "effective_visibility": "public", "can_manage": True,
    }}
    assert world.client.post(url, headers=world.signed, json=body).status_code == 200
    (changed,) = world.events
    assert (changed.source, changed.target) == ("human:user", "core")
    assert (changed.payload["previous_filename"], changed.payload["filename"]) == ("Inbox/quote.pdf", "Inbox/quote-v2.pdf")


def test_move_file_translates_refusals_without_changing_names(file_http):
    world = file_http
    mine = add_file(world, "mine", "Inbox/a.pdf", "application/pdf", b"mine")
    add_file(world, "taken", "Inbox/b.pdf", "application/pdf", b"taken")
    private = add_file(world, "private", "Inbox/olga.pdf", "application/pdf", b"private")
    shared = add_file(world, "shared", "Inbox/shared.pdf", "application/pdf", b"shared")
    private.visibility = shared.visibility = "private"
    world.access.acts["mia@issue.test"] = {mine.id}
    world.access.acts["vic@issue.test"] = {mine.id}
    world.access.reads["mia@issue.test"] = {shared.id}
    for file_id, headers, target, status in (
        (mine.id, world.signed, "Inbox/b.pdf", 409),
        (mine.id, world.signed, "Nowhere/a.pdf", 404),
        (mine.id, world.signed, "Inbox/", 400),
        (mine.id, world.signed, "inbox", 409),
        (mine.id, world.viewer, "Inbox/c.pdf", 403),
        (private.id, world.signed, "Inbox/mine.pdf", 404),
        (shared.id, world.signed, "Inbox/mine.pdf", 403),
        ("no-such-id", world.signed, "x.pdf", 404),
    ):
        response = world.client.post(f"/v1/files/{file_id}/move", headers=headers,
                                    json={"network": world.workspace, "path": target})
        assert (response.status_code, response.json()["code"]) == (status, status), response.text
        if headers == world.viewer:
            assert response.json() == {"code": 403, "message": "Only workspace members can move files", "data": None}
    assert (mine.filename, shared.filename, world.events) == ("Inbox/a.pdf", "Inbox/shared.pdf", [])


def test_base64_upload_uses_placement_for_a_bare_name_and_keeps_an_explicit_path(file_http, sign_in):
    world = file_http
    maya = sign_in({"id": world.workspace}, "maya")
    world.placement.default = "people/maya@issue.test/2026-12-08"
    for filename, expected in (
        ("photo.png", "people/maya@issue.test/2026-12-08/photo.png"),
        ("Reports/photo.png", "Reports/photo.png"),
    ):
        result = world.client.post("/v1/files/base64", headers=maya, json={
            "network": world.workspace, "filename": filename, "channel_name": "general",
            "content_base64": base64.b64encode(b"photo").decode(),
        })
        assert result.status_code == 200, result.text
        saved = result.json()["data"]
        assert saved["filename"] == expected
        assert world.records[saved["id"]].owner == "human:maya@issue.test"


def test_multipart_upload_identifies_the_signed_person_even_with_another_source(file_http, sign_in):
    world = file_http
    maya = sign_in({"id": world.workspace}, "maya")
    world.placement.default = "people/maya@issue.test/2026-12-08"
    response = world.client.post("/v1/files", headers=maya | world.machine,
                                 data={"network": world.workspace, "source": "human:someone-else@example.com"},
                                 files={"file": ("photo.png", b"photo", "image/png")})
    assert response.status_code == 200, response.text
    saved = response.json()["data"]
    record = world.records[saved["id"]]
    assert (saved["filename"], record.owner, record.visibility) == (
        "people/maya@issue.test/2026-12-08/photo.png", "human:maya@issue.test", "private")


def test_multipart_dm_upload_keeps_the_other_person_for_placement(file_http):
    world = file_http
    world.placement.default = "chat/บี กับ มายา/2026-12-08"
    response = world.client.post("/v1/files", headers=world.signed, data={
        "network": world.workspace, "dm_with": "bee@example.com",
    }, files={"file": ("a.png", b"x", "text/plain")})

    assert response.status_code == 200, response.text
    assert response.json()["data"]["filename"] == f"{world.placement.default}/a.png"
    (destination,) = [call[1:] for call in world.calls if isinstance(call, tuple) and call[0] == "placement"]
    assert destination == (None, "bee@example.com")


def test_upload_wire_checks_input_before_workspace_before_access(file_http, monkeypatch):
    world = file_http
    monkeypatch.setattr(config, "MAX_FILE_SIZE", 3)
    forged = {"network": "no-such-workspace"}
    big = world.client.post("/v1/files", data=forged, files={"file": ("a.txt", b"four", "text/plain")})
    assert (big.status_code, big.json()) == (400, {
        "code": 400, "message": "File too large. Maximum size: 0MB",
        "data": None,
    })
    missing = world.client.post("/v1/files", data=forged, files={"file": ("a.txt", b"ok", "text/plain")})
    assert (missing.status_code, missing.json()["message"]) == (404, "Network not found")
    denied = world.client.post("/v1/files", data={"network": world.workspace},
                               files={"file": ("a.txt", b"ok", "text/plain")},
                               headers={"X-Workspace-Token": "wrong"})
    assert (denied.status_code, denied.json()["message"]) == (401, "Invalid workspace credentials")
    for content, status, detail in (("abc", 400, "Invalid base64 content"), ("%%%", 404, "Network not found")):
        response = world.client.post("/v1/files/base64", json={
            **forged, "filename": "a.txt", "content_base64": content,
        })
        assert (response.status_code, response.json()["message"]) == (status, detail)
    assert world.records == {} and world.content == {} and world.events == []


def test_batch_upload_maps_the_multipart_fields_and_the_result(file_http):
    world = file_http
    url = "/v1/files/upload"

    def upload(files, **form):
        response = world.client.post(url, data={"network": world.workspace, **form},
                                     headers=world.machine, files=[("files", file) for file in files])
        assert response.status_code == 200, response.text
        return response.json()["data"]

    original = upload([("report.pdf", b"v1", "application/pdf")], path="docs")
    assert original["uploaded_count"] == 1
    (first,) = original["files"]
    assert (first["filename"], first["name"], first["kind"], first["type_group"]) == (
        "docs/report.pdf", "report.pdf", "pdf", "documents")
    renamed = upload([("report.pdf", b"v2", "application/pdf")], path="docs")
    (file,) = renamed["files"]
    assert (file["filename"], file["renamed_from"], file["replaced"]) == ("docs/report (2).pdf", "report.pdf", False)
    replacement = upload([("report.pdf", b"v3", "application/pdf")], path="docs", on_conflict="replace")
    (replaced,) = replacement["files"]
    assert (replaced["filename"], replaced["replaced"]) == ("docs/report.pdf", True) and replaced["id"] != first["id"]
    partial = upload([(".keep", b"", "text/plain"), ("real.txt", b"x", "text/plain")], path="docs")
    assert (partial["path"], partial["uploaded_count"], partial["skipped_count"]) == ("docs", 1, 1)
    assert partial["skipped"] == [{"filename": ".keep", "reason": "invalid_name"}]
    assert [record["name"] for record in partial["files"]] == ["real.txt"]


def test_batch_upload_without_a_path_returns_a_root_filename(file_http):
    response = file_http.client.post("/v1/files/upload", headers=file_http.machine,
                                     data={"network": file_http.workspace},
                                     files=[("files", ("top.txt", b"x", "text/plain"))])
    assert response.status_code == 200, response.text
    assert response.json()["data"]["files"][0]["filename"] == "top.txt"


def test_batch_upload_error_mode_reports_the_collision_and_accepts_the_other_file(file_http):
    add_file(file_http, "existing", "docs/r.txt", "text/plain", b"v1")
    response = file_http.client.post("/v1/files/upload", headers=file_http.machine,
                                     data={"network": file_http.workspace, "path": "docs", "on_conflict": "error"},
                                     files=[("files", ("r.txt", b"v2", "text/plain")),
                                            ("files", ("new.txt", b"x", "text/plain"))])
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["skipped"] == [{"filename": "r.txt", "reason": "exists"}]
    assert [f["name"] for f in data["files"]] == ["new.txt"]


def test_batch_upload_refuses_invalid_form_fields_and_missing_credentials(file_http):
    world = file_http
    for data, headers, status in (
        ({"path": "../escape"}, world.machine, 400),
        ({"on_conflict": "merge"}, world.machine, 400),
        ({}, {}, 401),
    ):
        response = world.client.post("/v1/files/upload", data={"network": world.workspace, **data}, headers=headers,
                                     files=[("files", ("a.txt", b"a", "text/plain"))])
        assert (response.status_code, response.json()["code"]) == (status, status), response.text
    assert world.records == {} and world.events == []


def test_content_save_serializes_the_replaced_record_and_hash(file_http):
    world = file_http
    original = b"# Notes\n\nfirst draft\n"
    file = add_file(world, "markdown", "notes.md", "text/markdown", original)
    text = "# Notes\n\nsecond draft — 编辑\n"
    data = text.encode("utf8")
    replaced = world.client.put(f"/v1/files/{file.id}/content", headers=world.machine, json={
        "network": world.workspace, "content": text, "base_sha256": hashlib.sha256(original).hexdigest(),
    })
    assert replaced.status_code == 200, replaced.text
    assert replaced.json() == {"code": 0, "message": "ok", "data": {
        "id": file.id, "filename": "notes.md", "content_type": "text/markdown", "size": len(data),
        "uploaded_by": None, "channel_name": None, "created_at": None, "sha256": hashlib.sha256(data).hexdigest(),
        "owner": None, "owner_label": None, "visibility": "public", "effective_visibility": "public",
        "can_manage": True,
    }}
    (event,) = world.events
    assert event.target == "core"
    assert event.payload == {"file_id": file.id, "filename": "notes.md", "content_type": "text/markdown",
                             "size": len(data)}


def test_content_save_maps_bad_type_stale_text_foreign_credentials_and_unknown_id(file_http):
    world = file_http
    original = b"v1\n"
    markdown = add_file(world, "markdown", "doc.md", "text/markdown", original)
    text = add_file(world, "plain", "data.txt", "text/plain", b"plain")
    world.content[markdown.storage_key] = b"v2\n"
    cases = [
        (text.id, world.machine, {"content": "changed"}, 400, "Only markdown files can be edited"),
        (markdown.id, world.machine, {"content": "v2 from someone else\n", "base_sha256": hashlib.sha256(original).hexdigest()},
         409, "This file changed since you opened it. Reload it to see the latest version."),
        (markdown.id, {"X-Workspace-Token": "wrong"}, {"content": "b"}, 401, "Invalid workspace credentials"),
        ("does-not-exist", world.machine, {"content": "x"}, 404, "File not found"),
    ]
    for file_id, headers, body, status, message in cases:
        response = world.client.put(f"/v1/files/{file_id}/content", headers=headers,
                                    json={"network": world.workspace, **body})
        assert response.status_code == status and response.json() == {"code": status, "message": message, "data": None}
    assert world.content[markdown.storage_key] == b"v2\n" and world.events == []


@pytest.fixture
def file_bot_http(file_http, db):
    from app.services import bot_issues

    world = file_http
    owner = "mia@issue.test"
    cfg = CloudAgentConfig(workspace_id=world.workspace, agent_name="grok", provider="openai",
                            model="test-model", api_key="test-key")
    db.add_all([cfg, WorkspaceMember(workspace_id=world.workspace, agent_name="grok", owner_email=owner)])
    db.commit()
    reference = bot_issues.run_reference(cfg, "channel/general", f"human:{owner}")
    world.access.roles[owner] = "member"
    return world, reference


@pytest.fixture
def grok_files_http(file_http, db):
    from app.services import grokbot_agent as grok

    world = file_http
    owner = "founder@pace6.tech"
    person = User(email=owner, display_name="Founder")
    db.add(person)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=world.workspace, user_id=person.id, role="member"))
    agent = CloudAgentConfig(workspace_id=world.workspace, agent_name="grok", provider=grok.GROKBOT_PROVIDER,
                             model="test-model", api_key="test-key")
    db.add_all([agent, WorkspaceMember(workspace_id=world.workspace, agent_name="grok", owner_email=owner)])
    db.commit()
    world.access.roles[owner] = "member"
    fields = {"a": agent.id, "c": "channel/general", "s": f"human:{owner}", "t": int(time.time())}
    key = grok.connection_key(world.workspace, owner)

    def request(tool, *, wake_event=None, **arguments):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call" if tool else "tools/list"}
        if tool:
            reference = grok._sign("grokbot-wake", {**fields, "e": wake_event})
            message["params"] = {"name": tool, "arguments": {"reference": reference, **arguments}}
        return {"headers": {grok.KEY_HEADER: key}, "json": message}

    def call(tool, *, wake_event=None, **arguments):
        response = world.client.post("/v1/mcp/grok", **request(tool, wake_event=wake_event, **arguments))
        assert response.status_code == 200
        return response.json()["result"]

    world.grok_request = request
    return world, call


def test_grok_file_upload_returns_the_base64_refusal_without_saving(grok_files_http):
    world, call = grok_files_http
    refusal = call("workspace_upload_file", name="b.bin", base64="not base64!")

    assert refusal["isError"] is True and "Invalid base64" in refusal["content"][0]["text"]
    assert not world.records and not world.events


def test_grok_file_upload_without_a_folder_carries_the_wake_room(grok_files_http):
    world, call = grok_files_http
    saved = call("workspace_upload_file", name="build.log", text="ok")

    assert saved["isError"] is False
    assert ("placement", "general", None) in world.calls
    (file,) = world.records.values()
    assert world.content[file.storage_key] == b"ok"


def test_grok_file_upload_refusal_names_the_lost_membership(grok_files_http):
    world, call = grok_files_http
    world.access.roles.pop("founder@pace6.tech")
    refusal = call("workspace_upload_file", name="a.md", text="a")

    assert refusal["isError"] is True and "no longer in this team" in refusal["content"][0]["text"]
    assert not world.records


def test_grok_can_read_an_attached_file_by_the_wake_senders_rights(grok_files_http, db):
    world, call = grok_files_http
    file = add_file(world, "salary", "Reports/salary.md", "text/markdown", b"Band C pays 80k.")
    file.owner, file.visibility = "human:founder@pace6.tech", "private"
    world.access.members[file.owner] = PersonReader("founder@pace6.tech", "member")
    world.access.rights["grok", file.id, "read"] = RightFact(True, True)
    world.access.shared.add("grok")
    db.add(EventRecord(id="grok-wake", network_id=world.workspace, type="workspace.message.posted", source=file.owner,
                       target="channel/general", timestamp=1000, payload={"attachments": [
                           {"fileId": file.id, "filename": "pay.md"},
                       ]}, metadata_={}))
    db.commit()

    attached = call("workspace_read_file", file_id=file.id, wake_event="grok-wake")
    assert attached["isError"] is False and "Band C pays 80k." in attached["content"][0]["text"]
    assert attached["content"][0]["text"].startswith(f"--- pay.md (text/markdown, file_id {file.id}) ---")
    by_path = call("workspace_read_file", path=file.filename, wake_event="grok-wake")
    assert by_path["isError"] is True and "Band C" not in str(by_path)


def test_grok_thread_lists_attachment_names_using_the_senders_rights(grok_file_post, db, monkeypatch):
    world, call, room, _messages = grok_file_post
    room("general")
    sender = "human:founder@pace6.tech"
    world.access.members[sender] = PersonReader("founder@pace6.tech", "member")
    report = add_file(world, "q3", "Reports/q3.md", "text/markdown", b"Revenue up 12%.")
    board = add_file(world, "board", "Reports/board.md", "text/markdown", b"Raise in March.")
    salary = add_file(world, "salary", "Reports/salary.md", "text/markdown", b"Band C pays 80k.")
    board.owner, board.visibility = "human:someone@pace6.tech", "private"
    salary.owner, salary.visibility = sender, "private"
    attachments = [{"fileId": record.id, "filename": f"a{index}.md"}
                   for index, record in enumerate((report, board, salary))]
    db.add(EventRecord(id="grok-wake", network_id=world.workspace, type="workspace.message.posted", source=sender,
                       target="channel/general", timestamp=1000, payload={"content": "see these", "attachments": attachments},
                       metadata_={}))
    db.commit()
    from app.business.conversations import BotThread

    operations, scope = conversations._binding

    def plan_bot_thread(*args):
        plan = operations.plan_bot_thread(*args)
        return BotThread(plan.addressed, ThreadHistory(None, None, False))

    monkeypatch.setattr(conversations, "_binding", (SimpleNamespace(plan_bot_thread=plan_bot_thread), scope))

    reply = call("workspace_read_thread", wake_event="grok-wake")
    listed = [line for line in reply["content"][0]["text"].splitlines() if line.startswith("- a")]

    assert listed == [f"- a0.md (text/markdown, 15 bytes), file_id: {report.id}",
                      f"- a2.md (text/markdown, 16 bytes), file_id: {salary.id}"]


def grok_reports(world):
    salary = add_file(world, "salary", "Reports/salary.md", "text/markdown", b"pay")
    board = add_file(world, "board", "Reports/board.md", "text/markdown", b"minutes")
    q3 = add_file(world, "q3", "Reports/q3.md", "text/markdown", b"q3")
    salary.owner, salary.visibility = "human:founder@pace6.tech", "private"
    board.owner, board.visibility = "human:someone@pace6.tech", "private"
    world.access.rights["grok", salary.id, "read"] = RightFact(True, True)
    world.access.rights["grok", salary.id, "act"] = RightFact(True, True)
    world.access.acts["grok"] = {q3.id}
    world.access.acts["founder@pace6.tech"] = {q3.id, salary.id}
    return q3, salary, board


def test_grok_restore_refusal_and_trash_counts_use_every_files_access(grok_files_http):
    world, call = grok_files_http
    files = grok_reports(world)
    entry = world.client.post("/v1/files/trash", headers=world.machine,
                              json={"network": world.workspace, "paths": ["Reports"]}).json()["data"]["entries"][0]
    trash_id = entry["trash_id"]
    listed = call("workspace_list_files", trash=True)["content"][0]["text"]
    assert "folder Reports, 2 files" in listed and trash_id in listed

    denied = call("workspace_manage_files", action="restore", trash_id=trash_id)
    assert denied["isError"] is True and "No trash entry with that trash_id that you may see." in denied["content"][0]["text"]
    assert {file.status for file in files} == {"deleted"}

    token, _ = mint_workspace_session({"email": "founder@pace6.tech", "display_name": "Founder", "email_verified": True})
    owner = {**world.machine, "Authorization": f"Bearer {token}"}
    world.access.credentials[owner["Authorization"]] = "member"
    route = "/v1/files/trash/restore"
    payload = {"network": world.workspace, "trash_ids": [trash_id]}
    refused = world.client.post(route, headers=owner, json=payload)
    assert (refused.status_code, refused.json()["message"]) == (403, "You cannot change 1 of the files in this trash entry")
    assert world.client.post(route, headers=world.machine, json=payload).json()["data"]["restored_count"] == 3
    assert [change.type for change in world.events] == ["workspace.folder.deleted", "workspace.file.restored"]


def test_grok_refused_folder_trash_leaves_the_records_and_events_alone(grok_files_http):
    world, call = grok_files_http
    files = grok_reports(world)
    before = set(world.records)

    refused = call("workspace_manage_files", action="trash", path="Reports")

    assert refused["isError"] is True
    assert refused["content"][0]["text"] == "Refused: You cannot change 1 of the files in this folder"
    assert set(world.records) == before and {file.status for file in files} == {"active"}
    assert world.events == []


def test_grok_file_management_records_each_change_as_the_bot_after_commit(grok_files_http, monkeypatch):
    world, call = grok_files_http
    q3, _salary, _board = grok_reports(world)

    def record(_db, _workspace, change, token):
        assert world.calls.count("commit") == len(world.events) + 1
        world.events.append(change)

    monkeypatch.setattr(boundary, "record_file_change", record)
    assert call("workspace_manage_files", action="create_folder", path="Plans")["isError"] is False
    assert call("workspace_manage_files", action="move", file_id=q3.id, to="Plans/")["isError"] is False
    assert call("workspace_manage_files", action="trash", path="Plans")["isError"] is False
    assert [(change.type, change.source) for change in world.events] == [
        ("workspace.folder.created", "openagents:grok"), ("workspace.file.updated", "openagents:grok"),
        ("workspace.folder.deleted", "openagents:grok"),
    ]
    (keep,) = [file for file in world.records.values() if file.filename == "Plans/.keep"]
    assert (keep.owner, keep.uploaded_by, keep.visibility) == ("openagents:grok", "openagents:grok", "public")


def test_grok_file_listing_settles_sharing_before_looking_up_the_folder(grok_files_http, monkeypatch):
    world, call = grok_files_http
    _q3, salary, board = grok_reports(world)
    own = add_file(world, "grok-own", "Reports/grok.md", "text/markdown", b"Bot notes")
    own.owner, own.visibility = "openagents:grok", "private"
    world.access.rights[("grok", own.id, "read")] = RightFact(True, False)
    world.access.shared.add("grok")
    original = world.record_port.folder_named

    def lookup(folder):
        found = original(folder)
        world.access.shared.clear()
        return found

    monkeypatch.setattr(world.record_port, "folder_named", lookup)
    first = call("workspace_list_files", folder="reports")["content"][0]["text"]
    assert "- Reports/q3.md ·" in first and own.filename in first
    assert salary.filename not in first and board.filename not in first
    second = call("workspace_list_files", folder="reports")["content"][0]["text"]
    assert "- Reports/salary.md ·" in second


def test_grok_lists_the_files_input_on_post_reply(grok_files_http):
    _, call = grok_files_http
    tools = call(None)["tools"]
    reply = next(tool for tool in tools if tool["name"] == "workspace_post_reply")
    assert "files" in reply["inputSchema"]["properties"]


@pytest.fixture
def grok_file_post(grok_files_http, db, monkeypatch):
    from app.boundary import bot_post_tools

    world, call = grok_files_http
    messages = []
    monkeypatch.setattr(bot_post_tools._binding[0], "files", boundary._operations)

    def room(name, visibility="public", member=True):
        channel = Channel(workspace_id=world.workspace, name=name, visibility=visibility)
        db.add(channel)
        db.flush()
        if member:
            db.add(ChannelMember(channel_id=channel.id, agent_name="grok"))
        db.commit()

    async def post_message(message, _key):
        messages.append(message)
        return RoomMessageReceipt(message)

    monkeypatch.setattr(conversations, "_room_posts", conversations._room_posts)
    conversations.bind_room_messages(SimpleNamespace(post_message=post_message), lambda *_args, **_kwargs: nullcontext())
    return world, call, room, messages


@pytest.mark.parametrize("private", [False, True], ids=["public-path", "private-id"])
def test_grok_passes_the_file_in_the_named_room_post(grok_file_post, private):
    world, call, room, messages = grok_file_post
    owner = PersonReader("founder@pace6.tech", "member")
    if private:
        room("founders", "private")
        file = add_file(world, "salary", "Reports/salary.md", "text/markdown", b"Band C pays 80k.")
        file.visibility, file.owner = "private", f"human:{owner.email}"
        world.access.rights["grok", file.id, "read"] = RightFact(True, True)
        world.access.audience = RoomAudience(False, (owner,))
        destination, body, wanted = "founders", "Bands.", file.id
    else:
        room("general")
        file = add_file(world, "q3", "Reports/q3.md", "text/markdown", b"Revenue up 12%.")
        destination, body, wanted = "general", "Q3, as asked.", file.filename

    posted = call("workspace_post_message", bot="grok", room=destination, text=body, files=[wanted])

    assert posted["isError"] is False
    (message,) = messages
    assert (message.target, [entry["fileId"] for entry in message.payload["attachments"]]) == (
        f"channel/{destination}", [file.id],
    )


def test_grok_file_only_reply_passes_one_attachment_and_uses_its_name_as_text(grok_file_post):
    world, call, room, messages = grok_file_post
    room("general")
    file = add_file(world, "q3", "Reports/q3.md", "text/markdown", b"Revenue up 12%.")
    posted = call("workspace_post_reply", files=[file.id, file.filename])
    assert posted["isError"] is False
    (message,) = messages
    assert message.payload["content"] == file.filename and len(message.payload["attachments"]) == 1

    empty = call("workspace_post_reply", text=" ", files=[])
    assert empty["isError"] is True and "Nothing to post" in empty["content"][0]["text"]
    assert call("workspace_post_reply", files=file.filename)["isError"] is True
    assert messages == [message]


@pytest.mark.smoke
@pytest.mark.parametrize("tool, destination, reason", [
    ("workspace_post_reply", "general", "not in this room"),
    ("workspace_post_message", "secret", "not in a room"),
])
def test_grok_file_post_refuses_the_room_without_the_bot(grok_file_post, tool, destination, reason):
    """The legacy Room membership read refuses both posting entries before Files."""
    world, call, room, messages = grok_file_post
    room(destination, member=False)
    file = add_file(world, "q3", "Reports/q3.md", "text/markdown", b"Revenue up 12%.")

    refused = call(tool, bot="grok", room=destination, text="x", files=[file.id])

    assert refused["isError"] is True and reason in refused["content"][0]["text"]
    assert messages == []


@pytest.mark.parametrize("public", [True, False], ids=["public-room", "private-room"])
def test_grok_refuses_a_file_narrower_than_the_rooms_audience(grok_file_post, public):
    world, call, room, messages = grok_file_post
    owner = PersonReader("founder@pace6.tech", "member")
    file = add_file(world, "salary", "Reports/salary.md", "text/markdown", b"Band C pays 80k.")
    file.owner, file.visibility = f"human:{owner.email}", "private"
    world.access.rights["grok", file.id, "read"] = RightFact(True, True)
    if public:
        room("general")
        result = call("workspace_post_reply", text="Bands.", files=[file.id])
        detail = "salary.md is not public"
    else:
        room("team", "private")
        world.access.audience = RoomAudience(False, (owner, PersonReader("teammate@pace6.tech", "member")))
        result = call("workspace_post_message", room="team", text="Bands.", files=[file.id])
        detail = "1 of its people could not open it"

    assert result["isError"] is True and detail in result["content"][0]["text"]
    assert messages == []


@pytest.fixture(params=["dots", "claude"])
def tool_door(file_http, db, request):
    from app.services import bot_issues, dots_agent

    world = file_http
    dot = request.param == "dots"
    bot, provider = ("dot", dots_agent.DOTS_PROVIDER) if dot else ("grok", "openai")
    owner = "founder@pace6.tech"
    cfg = CloudAgentConfig(workspace_id=world.workspace, agent_name=bot, provider=provider,
                            model="test-model", api_key="test-key")
    db.add_all([cfg, WorkspaceMember(workspace_id=world.workspace, agent_name=bot, owner_email=owner)])
    db.commit()
    world.access.roles[owner] = "member"
    if dot:
        path = f"/v1/mcp/dots/{dots_agent.connection_key(world.workspace, owner)}"
        headers = {}
    else:
        path = "/v1/mcp/bot"
        headers = {"Authorization": f"Bearer {bot_issues.run_reference(cfg, 'channel/general', f'human:{owner}')}"}

    def call(tool, **arguments):
        if dot:
            arguments["bot"] = bot
        response = world.client.post(path, headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments},
        })
        assert response.status_code == 200
        return response.json()["result"]

    return world, call, bot


def test_file_tool_door_keeps_the_original_file_management_results(tool_door):
    world, call, bot = tool_door
    dot = bot == "dot"
    q3 = add_file(world, "q3", "Reports/q3.md", "text/markdown", b"Revenue up 12%.")
    salary = add_file(world, "salary", "Reports/salary.md", "text/markdown", b"Band C pays 80k.")
    board = add_file(world, "board", "Reports/board.md", "text/markdown", b"Raise in March.")
    salary.visibility, salary.owner = "private", "human:founder@pace6.tech"
    board.visibility, board.owner = "private", "human:someone@pace6.tech"
    world.access.rights[bot, salary.id, "read"] = RightFact(True, True)
    world.access.acts[bot] = {q3.id}

    listed = call("workspace_list_files", folder="Reports")
    assert listed["isError"] is False
    text = listed["content"][0]["text"]
    assert salary.id in text and board.id not in text
    if dot:
        assert "Reports/q3.md · text/markdown" in text
    choice = {"file_id": salary.id} if dot else {"path": salary.filename}
    read = call("workspace_read_file", **choice)
    assert (read["isError"], read["content"][0]["text"].splitlines()[1]) == (False, "Band C pays 80k.")
    if dot:
        assert call("workspace_read_file", file_id=board.id)["isError"] is True

    saved = call("workspace_upload_file", folder="Plans", create_folder=True, name="plan.md", text="Ship it.")
    assert saved["isError"] is False
    (plan,) = [record for record in world.records.values() if record.filename == "Plans/plan.md"]
    source = f"openagents:{bot}"
    if dot:
        assert saved["content"][0]["text"].startswith("Saved Plans/plan.md, 8 B, text/markdown: file_id ")
        assert (plan.owner, plan.uploaded_by, plan.visibility, world.content[plan.storage_key]) == (
            source, source, "private", b"Ship it.",
        )
        destination = "Plans/"
        world.access.reads[bot] = {plan.id}
        world.access.acts[bot].add(plan.id)
    else:
        assert (plan.owner, plan.visibility, plan.channel_name) == (source, None, "general")
        made = call("workspace_manage_files", action="create_folder", path="Archive")
        assert (made["isError"], made["content"][0]["text"]) == (False, "Made the folder Archive.")
        destination = "Archive/"

    moved = call("workspace_manage_files", action="move", file_id=q3.id, to=destination)
    assert moved["isError"] is False
    if dot:
        assert moved["content"][0]["text"] == "Moved Reports/q3.md to Plans/q3.md."
    else:
        assert q3.filename == "Archive/q3.md"
    selection = {"path": "Plans"} if dot else {"file_id": q3.id}
    trash = call("workspace_manage_files", action="trash", **selection)
    assert trash["isError"] is False and q3.status == "deleted"
    trash_id = trash["content"][0]["text"].rsplit("trash_id ", 1)[1].split(" ", 1)[0]
    assert call("workspace_manage_files", action="restore", trash_id=trash_id)["isError"] is False
    assert q3.status == "active"
    events = ["workspace.file.uploaded", "workspace.file.updated",
              "workspace.folder.deleted" if dot else "workspace.file.deleted", "workspace.file.restored"]
    if not dot:
        events.insert(1, "workspace.folder.created")
    assert [(change.type, change.source) for change in world.events] == [(kind, source) for kind in events]


def test_file_tools_route_a_signed_run_and_preserve_the_text_only_reply(file_bot_http):
    from app.services import bot_issues

    world, reference = file_bot_http
    setup_note = bot_issues.run_note(reference, tool_only=True)
    assert "workspace_manage_files" in setup_note and "never say you sent or attached a file" in setup_note
    add_file(world, "q3", "Reports/q3.md", "text/markdown", b"Revenue up 12%.")

    def call(tool, **args):
        response = world.client.post("/v1/bot-tools", json={"reference": reference, "tool": tool, "args": args})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    listed = call("workspace_list_files", folder="Reports")
    assert listed["ok"] is True and "Reports/q3.md" in listed["text"]
    saved = call("workspace_upload_file", folder="Notes", create_folder=True, name="n.md", text="hi")
    assert saved["ok"] is True, saved
    (written,) = [file for file in world.records.values() if file.filename == "Notes/n.md"]
    assert written.owner == "openagents:grok"
    world.access.reads["grok"] = {written.id}
    world.access.acts["grok"] = {written.id}
    assert "hi" in call("workspace_read_file", path="Notes/n.md")["text"]
    photo = add_file(world, "photo", "Notes/p.png", "image/png", b"png")
    shown = call("workspace_read_file", file_id=photo.id)
    assert shown["ok"] is False and "text only" in shown["text"]
    world.access.acts["grok"].add(photo.id)
    assert call("workspace_manage_files", action="trash", path="Notes")["ok"] is True
    assert written.status == "deleted"


def test_file_bot_wire_keeps_by_id_by_path_and_shared_owner_denials(file_bot_http):
    world, reference = file_bot_http
    q3 = add_file(world, "q3", "Reports/q3.md", "text/markdown", b"Revenue up 12%.")
    salary = add_file(world, "salary", "Reports/salary.md", "text/markdown", b"Band C pays 80k.")
    salary.owner, salary.visibility = "human:mia@issue.test", "private"
    board = add_file(world, "board", "Reports/board.md", "text/markdown", b"Raise in March.")
    board.visibility = "private"
    add_file(world, "keep", "Empty/.keep", "text/plain", b"")
    for action in ("read", "act"):
        world.access.rights[("grok", salary.id, action)] = RightFact(True, True)

    def call(tool, **args):
        response = world.client.post("/v1/bot-tools", json={"reference": reference, "tool": tool, "args": args})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    folders = call("workspace_list_files")
    assert "Reports/ (2 files)" in folders["text"] and "Empty/ (0 files)" in folders["text"]
    lower = call("workspace_list_files", folder="reports")
    assert "Reports/q3.md · text/markdown" in lower["text"] and salary.id in lower["text"] and board.id not in lower["text"]
    assert "Revenue up 12%." in call("workspace_read_file", path=q3.filename)["text"]
    assert "Band C pays 80k." in call("workspace_read_file", file_id=salary.id)["text"]
    refused = call("workspace_read_file", file_id=board.id)
    assert refused["ok"] is False and "Raise in March" not in refused["text"]

    world.access.shared.add("grok")
    shared = call("workspace_list_files", folder="Reports")
    assert q3.filename in shared["text"] and salary.filename not in shared["text"]
    assert call("workspace_read_file", file_id=salary.id)["ok"] is False
    assert call("workspace_manage_files", action="trash", file_id=salary.id)["ok"] is False
    assert salary.status == "active"


def project_body(workspace, **fields):
    files = {
        "index.html": '<!doctype html><html><head><title>Game</title></head><body>'
                      '<img src="assets/chart.svg"><script>localStorage.getItem("best")</script></body></html>',
        "assets/chart.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>',
        "assets/site.css": "body{color:blue}",
        "assets/app.js": 'fetch("./data.json").then(r=>r.json())',
        "data.json": '{"count":12}',
    }
    return {"network": workspace, "title": "Dashboard", "entrypoint": "index.html",
            "files": [{"path": path, "content_base64": base64.b64encode(content.encode()).decode()}
                      for path, content in files.items()], **fields}


def test_project_wire_publishes_reads_and_updates_the_same_id(file_http):
    world = file_http
    world.rooms.rooms["settings-test"] = room_value("settings-test")
    world.room_access.viewable_rooms.add((MIA, "settings-test"))
    created = world.client.post("/v1/web-projects", headers=world.signed,
                                json=project_body(world.workspace, channel_name="settings-test", visibility="inherit"))
    assert created.status_code == 200, created.text
    old = created.json()["data"]
    proj = world.records[old["id"]]
    assert old == {"id": proj.id, "filename": "Dashboard.webproject.zip", "revision": old["revision"],
                   "entrypoint": "index.html", "file_count": 5}
    assert old["revision"]
    assert (proj.owner, proj.uploaded_by, proj.status, proj.size) == (
        "human:mia@issue.test", "human:mia@issue.test", "active", len(world.content[proj.storage_key]),
    )
    assert proj.id not in proj.storage_key
    (event,) = world.events
    assert (event.type, event.source, event.target, event.payload) == (
        "workspace.file.uploaded", "human:mia@issue.test", "channel/settings-test",
        {"file_id": proj.id, "filename": proj.filename, "content_type": proj.content_type, "size": proj.size},
    )
    world.access.acts["mia@issue.test"] = {proj.id}
    world.access.acts["vic@issue.test"] = {proj.id}
    world.access.reads["vic@issue.test"] = {proj.id}
    url = f"/v1/web-projects/{proj.id}"
    info = world.client.get(url, headers=world.signed, params={"network": world.workspace})
    assert info.status_code == 200, info.text
    assert info.json()["data"] == {"id": proj.id, "revision": old["revision"]}
    previewed = world.client.post(url + "/preview", headers=world.viewer, params={"network": world.workspace})
    assert previewed.status_code == 200, previewed.text
    assert previewed.json()["data"] == {"id": proj.id, "revision": old["revision"], "entrypoint": "index.html",
                                       "files": ["assets/app.js", "assets/chart.svg", "assets/site.css",
                                                 "data.json", "index.html"],
                                       "can_update": True, "expires_in": 3600,
                                       "preview_path": "/v1/project-preview/ticket-1/index.html"}

    update = project_body(world.workspace, title="Updated dashboard", expected_revision=old["revision"])
    changed = world.client.put(url, headers=world.signed, json=update)
    assert changed.status_code == 200, changed.text
    new = changed.json()["data"]
    assert (new["id"], new["filename"]) == (proj.id, "Updated dashboard.webproject.zip")
    assert new["revision"] != old["revision"] and (proj.channel_name, proj.visibility) == ("settings-test", None)
    expired = world.client.get("/v1/project-preview/ticket-1/index.html")
    assert expired.status_code == 404
    stale = world.client.put(url, headers=world.signed, json=update)
    assert (stale.status_code, stale.json()["detail"]) == (
        409, "The project changed. Refresh it before uploading an update.",
    )


@pytest.mark.parametrize("kind", ["web_project", "live_preview"])
@pytest.mark.parametrize("with_shared_token", [False, True], ids=["current_shared", "supplied_token"])
def test_publication_receipt_uses_the_request_token_or_the_shared_token_after_commit(
        file_http, monkeypatch, kind, with_shared_token):
    world = file_http
    opened = []
    original_scope = boundary._open_scope

    @contextmanager
    def scope(db, workspace_id):
        opened.append(db.get(Workspace, workspace_id))
        with original_scope(db, workspace_id):
            yield

    commit = world.work.commit

    def rotate_after_commit():
        commit()
        opened[-1].password_hash = "rotated-publication-test-token"

    monkeypatch.setattr(world.work, "commit", rotate_after_commit)
    monkeypatch.setattr(boundary, "record_file_change", owned_change_recording.record_file_change)
    monkeypatch.setattr(owned_change_recording, "_open_scope", lambda *args: nullcontext())
    monkeypatch.setattr(owned_change_recording, "_files", SimpleNamespace(record_file_change=world.events.append))
    headers = world.signed | (world.machine if with_shared_token else {})
    if kind == "web_project":
        route = "/v1/web-projects"
        body = project_body(world.workspace, visibility="private")
    else:
        route = "/v1/live-previews"
        body = {"network": world.workspace, "url": "https://example.test/", "visibility": "private"}
    with monkeypatch.context() as local:
        local.setattr(boundary, "_open_scope", scope)
        made = world.client.post(route, headers=headers, json=body)
    assert made.status_code == 200, made.text
    file_id = made.json()["data"]["id"]
    assert world.records[file_id].status == "active"
    assert [event.payload["file_id"] for event in world.events] == ([] if with_shared_token else [file_id])


@pytest.mark.parametrize("kind", ["web_project", "live_preview"])
def test_a_publication_response_and_receipt_read_their_own_facts_after_the_old_drop(file_http, kind):
    world = file_http
    project = kind == "web_project"
    path = "/v1/web-projects" if project else "/v1/live-previews"
    url = "https://example.test/signup-preview/index.html"
    original = project_body(world.workspace, visibility="private") if project else {
        "network": world.workspace, "url": url, "visibility": "private", "title": "Signup",
    }
    first = world.client.post(path, headers=world.signed, json=original)
    assert first.status_code == 200, first.text
    previous = first.json()["data"]
    file = world.records[previous["id"]]
    world.access.acts["mia@issue.test"] = {file.id}
    old_key = file.storage_key
    larger = b"the bytes committed by B"
    other_name = "Other.webproject.zip" if project else "Other title.livepreview.json"

    def committed_during_drop(key):
        assert key == old_key and world.calls.count("commit") == 2
        file.filename, file.storage_key, file.size = other_name, "competing-version", len(larger)
        world.content[file.storage_key] = larger

    world.opened_content.during_drop = committed_during_drop
    request = {**original, "title": "Next"}
    if project:
        request["expected_revision"] = previous["revision"]
    answer = world.client.put(f"{path}/{file.id}", headers=world.signed, json=request)
    assert answer.status_code == 200, answer.text
    after = answer.json()["data"]
    if project:
        assert (after["filename"], after["revision"]) == (
            other_name, hashlib.sha256(b"competing-version").hexdigest()[:24],
        )
    else:
        assert (after["title"], after["url"]) == ("Next", url)
    assert world.events[-1].payload == {
        "file_id": file.id, "filename": other_name, "content_type": file.content_type, "size": len(larger),
    }


@pytest.mark.parametrize("method, suffix", [("POST", "/preview"), ("PUT", "")])
def test_private_project_is_missing_to_the_viewer_for_preview_and_update(file_http, method, suffix):
    world = file_http
    created = world.client.post("/v1/web-projects", headers=world.signed,
                                json=project_body(world.workspace, visibility="private"))
    project_id = created.json()["data"]["id"]
    result = world.client.request(method, f"/v1/web-projects/{project_id}{suffix}", headers=world.viewer,
                                  params={"network": world.workspace}, json=project_body(world.workspace))

    assert result.status_code == 404


def test_project_replacement_maps_denied_act_and_a_failed_database_write(file_http, sign_in, monkeypatch):
    world = file_http
    mia = world.signed | world.machine
    ben = sign_in({"id": world.workspace}, "ben") | world.machine
    response = world.client.post("/v1/web-projects", headers=mia, json=project_body(world.workspace, visibility="private"))
    assert response.status_code == 200
    made = response.json()["data"]
    (file,) = world.records.values()
    assert (file.owner, file.visibility, file.filename) == ("human:mia@issue.test", "private", "Dashboard.webproject.zip")
    world.access.reads["ben@issue.test"] = {file.id}
    world.access.acts["mia@issue.test"] = {file.id}
    endpoint = f"/v1/web-projects/{made['id']}"
    update = project_body(world.workspace, title="Next", expected_revision=made["revision"])

    refused = world.client.put(endpoint, headers=ben, json=update)
    assert (refused.status_code, refused.json()["detail"]) == (403, "You cannot update this project.")

    def refuse_write():
        raise RuntimeError("refused file update")

    monkeypatch.setattr(world.client._transport, "raise_server_exceptions", False)
    monkeypatch.setattr(world.work, "write", refuse_write)
    assert world.client.put(endpoint, headers=mia, json=update).status_code == 500
    assert [change.type for change in world.events] == ["workspace.file.uploaded"]


@pytest.mark.parametrize("agent, channel, expected", [
    ("agent-alpha", "dm:human:test@example.com", "dm:human:test@example.com,openagents:agent-alpha"),
    ("agent-alpha", "dm:human:stranger@example.com", None),
    ("other-agent", "dm:human:test@example.com", None),
    ("agent-alpha", "general", "general"),
])
def test_web_project_agent_publication_keeps_the_dm_or_default_channel(file_http, db, agent, channel, expected):
    world = file_http
    db.add(WorkspaceMember(workspace_id=world.workspace, agent_name=agent))
    db.commit()
    world.rooms.chats.add(("openagents:agent-alpha", "human:test@example.com"))
    response = world.client.post("/v1/web-projects", headers=world.machine,
                                 json=project_body(world.workspace, source=f"openagents:{agent}",
                                                   channel_name=channel, visibility="inherit"))

    if expected is None:
        assert response.status_code == 404
    else:
        assert response.status_code == 200, response.text
        record = world.records[response.json()["data"]["id"]]
        assert record.channel_name == expected
        if channel.startswith("dm:"):
            assert record.visibility is None


def test_project_asset_wire_preserves_bundle_paths_headers_and_html_shim(file_http):
    world = file_http
    created = world.client.post("/v1/web-projects", headers=world.signed, json=project_body(world.workspace))
    project = created.json()["data"]
    response = world.client.post(f"/v1/web-projects/{project['id']}/preview",
                                 headers=world.signed, params={"network": world.workspace})
    preview = response.json()["data"]["preview_path"]
    base = preview.rsplit("/", 1)[0]
    page = world.client.get(preview)
    assert page.status_code == 200 and 'src="assets/chart.svg"' in page.text
    assert page.text.startswith("<!doctype html><html><head><script>(function(){function M()")
    policy = page.headers["content-security-policy"]
    assert "sandbox allow-scripts;" in policy and "connect-src testserver/v1/project-preview/" in policy
    assert "allow-same-origin" not in policy
    assert page.headers["cache-control"] == "no-store" and page.headers["access-control-allow-origin"] == "*"
    for path, mime in (
        ("assets/chart.svg", "image/svg+xml"), ("assets/site.css", "text/css"),
        ("assets/app.js", "text/javascript"), ("data.json", "application/json"),
    ):
        asset = world.client.get(f"{base}/{path}")
        assert asset.status_code == 200 and asset.headers["content-type"].startswith(mime)
    assert world.client.get(f"{base}/__openagents_project__.json").status_code == 404
    assert world.client.get(f"{base}/%2E%2E/secret").status_code == 404

    game = '<!doctype html><html><head><title>Game</title></head><body><script>localStorage.getItem("best")</script></body></html>'
    request = project_body(world.workspace, files=[
        {"path": path, "content_base64": base64.b64encode(data.encode()).decode()}
        for path, data in (("index.html", game), ("app.js", "localStorage.x"))
    ])
    posted = world.client.post("/v1/web-projects", headers=world.signed, json=request)
    assert posted.status_code == 200, posted.text
    project_id = posted.json()["data"]["id"]
    response = world.client.post(f"/v1/web-projects/{project_id}/preview", headers=world.signed,
                                 params={"network": world.workspace})
    game_path = response.json()["data"]["preview_path"]
    html = world.client.get(game_path).text
    assert html.startswith("<!doctype html><html><head><script>(function(){function M()")
    assert html.index("<script>(function") < html.index('localStorage.getItem("best")')
    assert world.client.get(game_path.rsplit("/", 1)[0] + "/app.js").text == "localStorage.x"


@pytest.mark.parametrize("method,suffix", [("GET", ""), ("GET", "/status"), ("PUT", "")],
                         ids=["detail", "status", "titleless-update"])
def test_live_preview_with_missing_stored_body_returns_not_found(file_http, method, suffix):
    world = file_http
    preview = add_file(world, "preview", "Preview.live-preview", LIVE_PREVIEW_TYPE, b"")
    del world.content[preview.storage_key]
    network = {"network": world.workspace}
    data = {"params": network} if method == "GET" else {
        "json": {**network, "url": "https://example.test", "source": "openagents:agent-alpha"},
    }
    response = world.client.request(method, f"/v1/live-previews/{preview.id}{suffix}", headers=world.machine, **data)

    assert (response.status_code, response.json()) == (404, {"detail": "Live preview not available."})


def test_live_preview_create_maps_a_valid_url_and_an_invalid_scheme(file_http):
    world = file_http
    url = "http://localhost:3000/"
    request = {"network": world.workspace, "visibility": "private", "url": url}
    response = world.client.post("/v1/live-previews", headers=world.signed, json=request)
    assert response.status_code == 200, response.text
    (file_id,) = world.records
    assert response.json() == {"code": 0, "message": "ok", "data": {
        "id": file_id, "url": url, "title": "localhost", "closed_browser_tabs": [],
    }}
    for changes, message in (
        ({"url": "ftp://x.test/"}, "Only https addresses can be previewed."),
        ({"visibility": "inherit"}, "Select a thread to inherit its sharing."),
    ):
        refused = world.client.post("/v1/live-previews", headers=world.signed, json={**request, **changes})
        assert refused.status_code == 400
        assert refused.json() == {"detail": message}


def test_private_live_preview_read_and_update_hide_the_record_from_other_members(file_http, sign_in):
    world = file_http
    other = sign_in({"id": world.workspace}, "ben") | world.machine
    mia = world.signed | world.machine
    original = "https://ray-retired-actual-advocate.trycloudflare.com/signup-preview/index.html"
    request = {"network": world.workspace, "url": original, "title": "Signup preview", "visibility": "private"}
    response = world.client.post("/v1/live-previews", headers=mia, json=request)
    assert response.status_code == 200, response.text
    preview = response.json()["data"]
    stored = world.records[preview["id"]]
    assert (stored.owner, stored.visibility) == ("human:mia@issue.test", "private")
    route = f"/v1/live-previews/{preview['id']}"
    world.access.acts["mia@issue.test"] = {preview["id"]}
    params = {"network": world.workspace}
    read = world.client.get(route, headers=mia, params=params)
    assert read.json()["data"] == {"id": preview["id"], "url": original, "title": "Signup preview", "can_update": True}
    denied_read = world.client.get(route, headers=other, params=params)
    assert denied_read.status_code == 404 and denied_read.json() == {"detail": "Live preview not available."}
    denied_update = world.client.put(route, headers=other, json={**params, "url": original})
    assert denied_update.status_code == 404 and denied_update.json() == denied_read.json()
    assert [change.type for change in world.events] == ["workspace.file.uploaded"]
    moved = "https://other-name.trycloudflare.com/"
    updated = world.client.put(route, headers=world.signed, json={**params, "url": moved})
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"] == {
        "id": preview["id"], "url": moved, "title": "Signup preview", "closed_browser_tabs": [],
    }


def test_project_create_maps_the_first_refusal_and_keeps_ghost_and_empty_rooms(file_http):
    world = file_http
    world.rooms.rooms.update(secret=room_value("secret"), gone=room_value("gone", status="deleted"))
    world.room_access.viewable_rooms.add((MIA, "gone"))
    route = "/v1/web-projects"
    blank = {"title": "  ", "entrypoint": "missing.html"}
    for request, status, reason in (
        ({**blank, "channel_name": "secret", "visibility": "inherit"}, 404, "Thread not available."),
        ({**blank, "channel_name": "gone", "visibility": "inherit"}, 404, "Thread not available."),
        ({**blank, "channel_name": "dm:human:ben@issue.test", "visibility": "inherit"}, 404, "Thread not available."),
        ({**blank, "visibility": "inherit"}, 400, "Select a thread to inherit its sharing."),
        ({**blank, "visibility": "private"}, 400, "Enter a project name."),
        ({"entrypoint": "missing.html", "visibility": "private"}, 400,
         "The entry page was not included in the project."),
    ):
        response = world.client.post(route, headers=world.signed, json=project_body(world.workspace, **request))
        assert (response.status_code, response.json()["detail"]) == (status, reason)
    assert not world.events and not world.records and not world.content
    for name, visibility in (("ghost", "inherit"), ("", "private")):
        saved = world.client.post(route, headers=world.signed,
                                  json=project_body(world.workspace, channel_name=name, visibility=visibility)).json()["data"]
        assert world.records[saved["id"]].channel_name == name
    assert [event.target for event in world.events] == ["channel/ghost", "core"]


def test_project_update_maps_revision_and_permissions_before_parsing_the_bundle(file_http, sign_in):
    world = file_http
    other = sign_in({"id": world.workspace}, "ben")
    first = world.client.post("/v1/web-projects", headers=world.signed,
                              json=project_body(world.workspace, visibility="private")).json()["data"]
    file = world.records[first["id"]]
    world.access.acts["mia@issue.test"] = {file.id}
    original = file.storage_key
    url = f"/v1/web-projects/{file.id}"
    stale = project_body(world.workspace, title="  ", entrypoint="missing.html", expected_revision="stale")

    def refuse(headers, body, code, detail):
        response = world.client.put(url, headers=headers, json=body)
        assert (response.status_code, response.json()["detail"]) == (code, detail)

    refuse(other, stale, 404, "Project not available.")
    world.access.reads["ben@issue.test"] = {file.id}
    refuse(other, stale, 403, "You cannot update this project.")
    refuse(world.signed, stale, 409, "The project changed. Refresh it before uploading an update.")
    matching = {**stale, "expected_revision": first["revision"]}
    refuse(world.signed, matching, 400, "Enter a project name.")
    refuse(world.signed, {**matching, "title": "Dashboard"}, 400, "The entry page was not included in the project.")
    mime = file.content_type
    file.content_type = "application/zip"
    refuse(world.signed, {**matching, "title": "Dashboard"}, 404, "Project not available.")
    file.content_type = mime
    assert (file.storage_key, file.filename) == (original, "Dashboard.webproject.zip")
    assert list(world.content) == [original] and len(world.events) == 1

    world.access.acts["ben@issue.test"] = {file.id}
    updated = world.client.put(url, headers=other, json=project_body(
        world.workspace, title="  Next  ", channel_name="nowhere", visibility="public", expected_revision=first["revision"],
    ))
    assert updated.status_code == 200, updated.text
    assert (file.filename, file.channel_name, file.visibility, file.owner, file.uploaded_by) == (
        "Next.webproject.zip", None, "private", "human:mia@issue.test", "human:mia@issue.test",
    )
    assert file.storage_key != original and list(world.content) == [file.storage_key]
    assert updated.json()["data"] == {"id": file.id, "filename": file.filename,
                                      "revision": hashlib.sha256(file.storage_key.encode()).hexdigest()[:24],
                                      "entrypoint": "index.html", "file_count": 5}
    assert [(e.type, e.source, e.target, e.payload["filename"]) for e in world.events] == [
        ("workspace.file.uploaded", "human:mia@issue.test", "core", "Dashboard.webproject.zip"),
        ("workspace.file.uploaded", "human:ben@issue.test", "core", "Next.webproject.zip"),
    ]


def test_live_preview_commit_keeps_the_room_and_stored_title_on_an_inherited_update(file_http):
    world = file_http
    world.rooms.rooms["r1"] = room_value("r1")
    world.room_access.viewable_rooms.add((MIA, "r1"))
    home = "/v1/live-previews"
    original = "https://ray-retired-actual-advocate.trycloudflare.com/signup-preview/index.html"
    request = {"network": world.workspace}
    created = world.client.post(home, headers=world.signed, json={
        **request, "url": f"  {original}  ", "channel_name": "r1",
    }).json()["data"]
    file = world.records[created["id"]]
    host = "ray-retired-actual-advocate.trycloudflare.com"
    assert created == {"id": file.id, "title": host, "url": original, "closed_browser_tabs": []}
    assert (file.owner, file.uploaded_by, file.channel_name, file.visibility, file.filename, file.content_type) == (
        "human:mia@issue.test", "human:mia@issue.test", "r1", None, f"{host}.livepreview.json",
        "application/vnd.openagents.live-preview+json",
    )
    first = file.storage_key
    assert json.loads(world.content[first]) == {"url": original, "title": host}
    (event,) = world.events
    assert (event.type, event.payload) == ("workspace.file.uploaded", {
        "file_id": file.id, "filename": file.filename, "content_type": file.content_type, "size": file.size,
    })
    world.access.reads["mia@issue.test"] = {file.id}
    world.access.acts["mia@issue.test"] = {file.id}
    route = f"{home}/{file.id}"
    assert world.client.get(route, headers=world.signed, params=request).json()["data"] == {
        "id": file.id, "title": host, "url": original, "can_update": True,
    }
    other = "https://other.example.test/"
    kept = world.client.put(route, headers=world.signed, json={
        **request, "url": other, "title": "   ", "channel_name": "nowhere", "visibility": "public",
    }).json()["data"]
    assert kept == {"id": file.id, "title": host, "url": other, "closed_browser_tabs": []}
    assert (file.filename, file.channel_name, file.visibility) == (f"{host}.livepreview.json", "r1", None)
    assert file.storage_key != first and list(world.content) == [file.storage_key]
    assert json.loads(world.content.pop(file.storage_key)) == {"url": other, "title": host}
    missing = world.client.put(route, headers=world.signed, json={**request, "url": original})
    assert (missing.status_code, missing.json()["detail"]) == (404, "Live preview not available.")
    named = world.client.put(route, headers=world.signed, json={**request, "url": original, "title": "Again"})
    assert named.json()["data"]["title"] == "Again" and file.filename == "Again.livepreview.json"
    assert len(world.events) == 3


def test_live_preview_checks_the_url_before_the_room_or_update_permissions(file_http, sign_in):
    world = file_http
    world.rooms.rooms["secret"] = room_value("secret")
    other = sign_in({"id": world.workspace}, "ben")
    route = "/v1/live-previews"
    bad = {"network": world.workspace, "url": "http://example.com/"}
    valid = {**bad, "url": "https://ray-retired-actual-advocate.trycloudflare.com/signup-preview/index.html"}
    use_https = ("Use an https address. Browsers block plain http pages inside the workspace; "
                 "a tunnel such as cloudflared gives your local server an https address.")
    for body, code, detail in (
        ({**bad, "channel_name": "secret"}, 400, use_https),
        ({**valid, "channel_name": "secret"}, 404, "Thread not available."),
        (valid, 400, "Select a thread to inherit its sharing."),
    ):
        refused = world.client.post(route, headers=world.signed, json=body)
        assert (refused.status_code, refused.json()["detail"]) == (code, detail)
    saved = world.client.post(route, headers=world.signed, json={**valid, "title": "Signup", "visibility": "private"})
    file_id = saved.json()["data"]["id"]
    for body, has_read, code, detail in (
        (bad, False, 400, use_https),
        (valid, False, 404, "Live preview not available."),
        (valid, True, 403, "You cannot update this live preview."),
    ):
        if has_read:
            world.access.reads["ben@issue.test"] = {file_id}
        denied = world.client.put(f"{route}/{file_id}", headers=other, json=body)
        assert (denied.status_code, denied.json()["detail"]) == (code, detail)
    assert [event.type for event in world.events] == ["workspace.file.uploaded"]


def test_live_preview_status_reads_the_stored_url_and_maps_the_probe(file_http, monkeypatch):
    import httpx

    from app.business.file_publications import LIVE_PREVIEW_TYPE
    from app.net_security import SafeFetchResult
    from app.routers import live_previews

    url = "https://ray-retired-actual-advocate.trycloudflare.com/signup-preview/index.html"
    preview = add_file(file_http, "preview", "site.livepreview.json", LIVE_PREVIEW_TYPE,
                       ('{"url": "' + url + '", "title": "Site"}').encode())

    async def fetch(address, **kwargs):
        assert address == url
        return SafeFetchResult(content=b"", status_code=200, headers=httpx.Headers({"X-Frame-Options": "DENY"}),
                               final_url=url, truncated=False)

    monkeypatch.setattr(live_previews, "safe_fetch", fetch)
    response = file_http.client.get(f"/v1/live-previews/{preview.id}/status", headers=file_http.signed,
                                   params={"network": file_http.workspace})
    assert response.status_code == 200, response.text
    assert response.json() == {"code": 0, "message": "ok", "data": {
        "url": url, "state": "up", "status_code": 200, "embeddable": False,
    }}
