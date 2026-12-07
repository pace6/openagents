# -*- coding: utf-8 -*-
"""
Tests for PUT /v1/files/{file_id}/content — saving an edited markdown file.

Markdown only: other kinds are refused. A save carrying the hash of the bytes
the editor opened is refused with 409 when the file changed in between.
"""

import hashlib

from app.models import FileRecord
from app.storage import get_file_store


def _headers(workspace):
    return {"X-Workspace-Token": workspace["token"]}


def _upload(client, workspace, filename, data, content_type):
    resp = client.post(
        "/v1/files",
        data={"network": workspace["id"]},
        files={"file": (filename, data, content_type)},
        headers=_headers(workspace),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"]


def _put(client, workspace, file_id, **body):
    return client.put(
        f"/v1/files/{file_id}/content",
        json={"network": workspace["id"], **body},
        headers=_headers(workspace),
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_saves_markdown_in_place(client, db, workspace):
    original = b"# Notes\n\nfirst draft\n"
    file_id = _upload(client, workspace, "notes.md", original, "text/markdown")
    old_key = db.get(FileRecord, file_id).storage_key

    edited = "# Notes\n\nsecond draft — 编辑\n"
    resp = _put(client, workspace, file_id, content=edited, base_sha256=_sha(original))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["id"] == file_id
    assert data["size"] == len(edited.encode("utf-8"))
    assert data["sha256"] == _sha(edited.encode("utf-8"))

    download = client.get(f"/v1/files/{file_id}", headers=_headers(workspace))
    assert download.status_code == 200
    assert download.content.decode("utf-8") == edited

    db.expire_all()
    record = db.get(FileRecord, file_id)
    assert record.storage_key != old_key and not get_file_store().exists(old_key)
    assert get_file_store().read(record.storage_key).decode("utf-8") == edited

    page = client.get("/v1/events", params={"network": workspace["id"], "type": "workspace.file.updated"},
                      headers=_headers(workspace))
    assert page.status_code == 200, page.text
    (event,) = page.json()["data"]["events"]
    assert event["target"] == "core" and event["visibility"] == "channel"
    assert event["payload"] == {"file_id": file_id, "filename": record.filename, "content_type": "text/markdown",
                                "size": len(edited.encode("utf-8"))}


def test_refuses_a_stale_save(client, workspace):
    original = b"v1\n"
    file_id = _upload(client, workspace, "doc.md", original, "text/markdown")
    assert _put(client, workspace, file_id, content="v2\n", base_sha256=_sha(original)).status_code == 200

    stale = _put(client, workspace, file_id, content="v2 from someone else\n", base_sha256=_sha(original))
    assert stale.status_code == 409

    download = client.get(f"/v1/files/{file_id}", headers=_headers(workspace))
    assert download.content == b"v2\n"


def test_refuses_non_markdown(client, workspace):
    file_id = _upload(client, workspace, "data.txt", b"plain", "text/plain")
    resp = _put(client, workspace, file_id, content="changed")
    assert resp.status_code == 400


def test_overlapping_edits_keep_winner_and_discard_losing_object(client, workspace, db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    file_id = _upload(client, workspace, "shared.md", b"zero", "text/markdown")
    store = get_file_store()
    save = store.save
    slow, release = Event(), Event()
    staged = {}
    def delayed_save(ws, fid, name, data):
        staged[data] = save(ws, fid, name, data)
        if data == b"slow":
            slow.set()
            assert release.wait(5)
        return staged[data]
    monkeypatch.setattr(store, "save", delayed_save)
    with ThreadPoolExecutor(1) as pool:
        losing = pool.submit(_put, client, workspace, file_id, content="slow", base_sha256=_sha(b"zero"))
        try:
            assert slow.wait(5)
            assert _put(client, workspace, file_id, content="fast", base_sha256=_sha(b"zero")).status_code == 200
        finally:
            release.set()
        assert losing.result(timeout=5).status_code == 409
    assert db.get(FileRecord, file_id).storage_key == staged[b"fast"]
    assert store.read(staged[b"fast"]) == b"fast" and not store.exists(staged[b"slow"])


def test_unknown_file_is_404(client, workspace):
    assert _put(client, workspace, "does-not-exist", content="x").status_code == 404


def test_requires_a_valid_token(client, workspace):
    file_id = _upload(client, workspace, "a.md", b"a", "text/markdown")
    resp = client.put(
        f"/v1/files/{file_id}/content",
        json={"network": workspace["id"], "content": "b"},
        headers={"X-Workspace-Token": "wrong"},
    )
    assert resp.status_code == 401
