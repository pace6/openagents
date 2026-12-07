"""Authenticated progressive downloads and the media tab used by the phone player."""
from io import BytesIO
import asyncio
import sys
from unittest.mock import Mock

import pytest

from app import storage
from app.models import FileRecord
from app.routers import files
from app.storage import FallbackFileStore, LocalFileStore, S3FileStore
from tests.test_file_rights import _add
from tests.test_shared_in_chat import _get, _say
from tests.test_visibility import _bearer, _create_thread, people, no_push  # noqa: F401


@pytest.fixture
def clip(db, workspace, people, tmp_path, monkeypatch):
    store = LocalFileStore(tmp_path)
    data = bytes(range(256)) * 4096
    fid = _add(db, workspace, "clip.mp4", "mia", "private", "video/mp4")
    row = db.get(FileRecord, fid)
    row.size = len(data)
    row.storage_key = store.save(workspace["id"], fid, "clip.mp4", data)
    db.commit()
    monkeypatch.setattr(files, "get_file_store", lambda: store)
    # The download reads its bytes through Files (infrastructure/file_storage.py).
    monkeypatch.setattr(storage, "get_file_store", lambda: store)
    monkeypatch.setattr(store, "read", lambda *a: pytest.fail("video downloaded into memory before playback"))
    return fid, data, store


@pytest.mark.parametrize("r,first,last", [("bytes=0-1", 0, 1), ("bytes=16-4095", 16, 4095),
    ("bytes=-7", -7, -1), ("bytes=1048570-", -6, -1), ("bytes=1048575-9999999", -1, -1)])
def test_probe_seek_and_suffix(client, clip, r, first, last):
    fid, data, _ = clip
    first, last = first % len(data), last % len(data)
    resp = client.get(f"/v1/files/{fid}", headers={**_bearer("mia"), "Range": r, "Accept-Encoding": "gzip"})
    assert resp.status_code == 206 and resp.content == data[first:last + 1]
    assert resp.headers["content-range"] == f"bytes {first}-{last}/{len(data)}"
    assert resp.headers["content-length"] == str(last - first + 1)
    assert "content-encoding" not in resp.headers
    assert resp.headers["accept-ranges"] == "bytes" and resp.headers["content-type"] == "video/mp4"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-disposition"].startswith("attachment;")


def test_stream_full_and_invalid_then_check_access_first(client, clip, monkeypatch):
    fid, data, store = clip
    path = f"/v1/files/{fid}"
    for headers in ({}, {"Range": "bytes=0-1", "If-Range": '"stale"'},
                    {"Range": "bytes=8-2"}, {"Range": "bytes=abc"}, {"Range": "bytes= 0-1"}):
        response = client.get(path, headers={**_bearer("mia"), **headers})
        assert response.status_code == 200 and response.content == data
    monkeypatch.setattr(store, "open_stream", lambda *a: pytest.fail("storage touched"))
    for value in ("bytes=9999999-", "bytes=-0"):
        response = client.get(path, headers={**_bearer("mia"), "Range": value})
        assert response.status_code == 416 and response.headers["content-range"] == f"bytes */{len(data)}"
    for headers in ({}, _bearer("vic")):
        response = client.get(path, headers={**headers, "Range": "bytes=9999999-"})
        assert response.status_code in (401, 403) and "content-range" not in response.headers


def test_s3_requests_only_the_selected_bytes_and_fallback_preserves_seek(tmp_path):
    s3 = object.__new__(S3FileStore)
    s3.s3, s3.bucket = Mock(), "video"
    body = BytesIO(b"bc")
    s3.s3.get_object.return_value = {"Body": body}
    assert s3.open_stream("clip", (1, 2)) is body
    s3.s3.get_object.assert_called_once_with(Bucket="video", Key="clip", Range="bytes=1-2")
    local = LocalFileStore(tmp_path)
    key = local.save("w", "f", "clip.mp4", b"abcd")
    class Missing(Exception): pass
    s3.s3.exceptions.NoSuchKey = Missing
    s3.s3.get_object.side_effect = Missing()
    with FallbackFileStore(s3, local).open_stream(key, (1, 2)) as source:
        assert source.read(2) == b"bc"


def test_binary_upload_has_video_mime_on_the_opaque_url(clip, db, client):
    fid, _, _ = clip
    db.get(FileRecord, fid).content_type = "application/octet-stream"
    db.commit()
    response = client.get(f"/v1/files/{fid}", headers={**_bearer("mia"), "Range": "bytes=0-1"})
    assert response.status_code == 206 and response.headers["content-type"] == "video/mp4"
    assert response.headers["content-disposition"].startswith("attachment;")


def test_media_includes_readable_links_and_attachments_in_rooms_and_dms(client, workspace, people, db):
    _create_thread(client, workspace, name="sales", by="adam", visibility="public")
    video = _add(db, workspace, "Pace6/clip.mp4", "mia", "private", "application/octet-stream")
    photo = _add(db, workspace, "photo.png", "mia", "private", "image/png")
    hidden = _add(db, workspace, "private.mp4", "adam", "private", "video/mp4")
    contents = f"[clip](/v1/files/{video}) /v1/files/{hidden}"
    _say(db, workspace, 1, "channel/sales", contents, attachments=[{"fileId": video}, {"file_id": photo}])
    _say(db, workspace, 2, "channel/sales", f"https://another.example/v1/files/{video}")
    _say(db, workspace, 3, "channel/sales", contents, meta={"recalled": True})
    _say(db, workspace, 4, "human:mia@acme.test", contents)
    for query, expected in [({"channel": "sales"}, [video, photo]), ({"person": "adam@acme.test"}, [video])]:
        response = _get(client, workspace, kind="media", **query)
        assert [i["file_id"] for i in response.json()["data"]["items"]] == expected
    assert _get(client, workspace, "vic", kind="media", person="adam@acme.test").json()["data"]["items"] == []


def test_private_channel_trashed_and_proxy_aliases(client, db, workspace, people, monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://team.erawan.cloud")
    monkeypatch.setenv("WORKSPACE_FILE_LINK_HOSTS", "pixelteam-workspace.erawan.app,pace6.erawan.cloud,customer.test")
    _create_thread(client, workspace, name="private", by="adam")
    assert _get(client, workspace, kind="media", channel="private").status_code == 404
    gone = _add(db, workspace, "gone.mp4", "adam", "private", "video/mp4")
    db.get(FileRecord, gone).status = "deleted"
    db.commit()
    live = _add(db, workspace, "keep.mp4", "adam", "private", "video/mp4")
    for n, host in enumerate(("team.erawan.cloud", "pixelteam-workspace.erawan.app", "pace6.erawan.cloud", "customer.test")):
        _say(db, workspace, n, "channel/private", f"https://{host}/v1/files/{live} /v1/files/{gone}")
    rows = _get(client, workspace, "adam", kind="media", channel="private").json()["data"]["items"]
    assert [r["file_id"] for r in rows] == [live] * 4


def test_html_range_remains_an_attachment_and_short_object_is_rejected(client, clip, db):
    fid, data, _ = clip
    row = db.get(FileRecord, fid)
    row.content_type = "text/html"
    row.filename = "document.html"
    db.commit()
    def request():
        return client.get(f"/v1/files/{fid}", headers={**_bearer("mia"), "Range": "bytes=0-1"})
    r = request()
    assert r.status_code == 206 and r.content == data[:2]
    assert r.headers["content-type"].startswith("text/html") and r.headers["content-disposition"].startswith("attachment;")
    row.size += 100
    db.commit()
    assert request().status_code == 500


def test_s3_download_disconnect_closes_upstream_body(client, clip, monkeypatch):
    fid, data, _ = clip
    body = BytesIO(data)
    s3 = object.__new__(S3FileStore)
    s3.s3, s3.bucket = Mock(), "video"
    s3.s3.get_object.return_value = {"Body": body, "ContentRange": f"bytes 0-{len(data)-1}/{len(data)}"}
    monkeypatch.setattr(storage, "get_file_store", lambda: s3)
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
        await asyncio.wait_for(client.app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "method": "GET", "scheme": "http", "http_version": "1.1", "server": ("testserver", 80),
            "client": ("test", 123), "root_path": "", "path": f"/v1/files/{fid}", "query_string": b"",
            "headers": [(b"authorization", b"Bearer mia"), (b"range", b"bytes=0-")]}, receive, send), 5)
        assert delivered.is_set()
    asyncio.run(run())
    assert s3.s3.get_object.call_count == 1
    args = s3.s3.get_object.call_args.kwargs
    assert args["Range"] == f"bytes=0-{len(data)-1}" and args["Key"].endswith(f"/{fid}/clip.mp4")
    assert body.closed


def test_posters_are_authorized_before_storage_and_use_a_bounded_prefix(client, clip, monkeypatch):
    from app.services import video_poster
    from app.services import poster_sample
    fid, data, store = clip
    saved = {}
    monkeypatch.setattr(video_poster.cache, "get_bytes", saved.get)
    monkeypatch.setattr(video_poster.cache, "set_bytes", lambda k, v, ttl: saved.update({k: v}))
    decode = Mock(return_value=Mock(returncode=0, stdout=b"\xff\xd8test"))
    monkeypatch.setattr(video_poster.subprocess, "run", decode)
    monkeypatch.setattr(video_poster, "_sample", lambda store, key, size, out, deadline: poster_sample.write_sample(store, key, size, out))
    stream = Mock(wraps=store.open_stream)
    monkeypatch.setattr(store, "open_stream", stream)
    path = f"/v1/files/{fid}/poster"
    assert client.get(path, headers=_bearer("vic")).status_code == 403
    assert not stream.called
    for _ in range(2):
        assert client.get(path, headers=_bearer("mia")).json()["data"]["image"].startswith("data:image/jpeg;base64,")
    assert stream.call_count == decode.call_count == 1
    assert stream.call_args.args[1:] == ((0, min(len(data), poster_sample.MEDIA)-1), len(data))
    assert set(decode.call_args.kwargs["env"]) == {"PATH"}
    argv = decode.call_args.args[0]
    assert argv[argv.index("-codec_whitelist") + 1] == "h264,hevc,vp8,vp9,av1,libdav1d,mpeg4"
    assert argv[argv.index("-protocol_whitelist") + 1] == "fd"
    if sys.platform == "linux":
        assert argv[:5] == ["/usr/bin/prlimit", "--as=805306368:805306368", "--cpu=2:3", "--core=0:0", "--"]
    assert client.get(path, headers=_bearer("vic")).status_code == 403


def test_poster_checks_hidden_channel_and_other_workspace_before_lookup(client, workspace, people, db, monkeypatch):
    from app.services import video_poster
    _create_thread(client, workspace, name="hidden", by="adam")
    fid = _add(db, workspace, "internal.mp4", "adam", None, "video/mp4")
    db.get(FileRecord, fid).channel_name = "hidden"
    db.commit()
    other = client.post("/v1/workspaces", json={"name": "Other", "agent_name": "other", "creator_email": "else@example.com"}).json()["data"]
    foreign = _add(db, {"id": other["workspaceId"]}, "foreign.mp4", "else", "public", "video/mp4")
    monkeypatch.setattr(video_poster, "poster", Mock(return_value="authorized"))
    assert client.get(f"/v1/files/{fid}/poster", headers=_bearer("mia")).status_code == 403
    assert client.get(f"/v1/files/{foreign}/poster", headers={"X-Workspace-Token": workspace["token"]}).status_code == 401
    video_poster.poster.assert_not_called()
    assert client.get(f"/v1/files/{fid}/poster", headers=_bearer("adam")).json()["data"]["image"] == "authorized"


def test_full_text_uses_gzip_but_ranges_and_video_do_not(client, clip, db, monkeypatch):
    fid, data, store = clip
    path = f"/v1/files/{fid}"
    headers = {**_bearer("mia"), "Accept-Encoding": "gzip"}
    assert "content-encoding" not in client.get(path, headers=headers).headers
    row = db.get(FileRecord, fid)
    row.filename, row.content_type = "report.md", "text/markdown"
    db.commit()
    monkeypatch.setattr(store, "read", lambda key: data)
    assert client.get(path, headers=headers).headers["content-encoding"] == "gzip"
    partial = client.get(path, headers={**headers, "Range": "bytes=0-2047"})
    assert partial.status_code == 206 and "content-encoding" not in partial.headers


def test_poster_slots_use_verified_credentials(client, workspace, people, db, monkeypatch):
    from app.models import Node, User
    from app.services import video_poster as vp
    from sqlalchemy import select
    fid = _add(db, workspace, "shared.mp4", "mia", "public", "video/mp4")
    node = Node(workspace_id=workspace["id"], node_key="one", token="fixture-device")
    db.add(node)
    db.commit()
    seen = []
    def busy(_store, _id, _key, _size, requester):
        seen.append(requester)
        raise vp.PosterBusy()
    monkeypatch.setattr(vp, "poster", busy)
    def visit(file_id, headers):
        r = client.get(f"/v1/files/{file_id}/poster", headers=headers)
        assert r.status_code == 429 and r.headers["Retry-After"] == "1"
    for token, expected in [(workspace["token"], ("workspace", workspace["id"])), (node.token, ("node", node.id))]:
        for label in ({}, {"X-Agent-Name": "agent-alpha"}):
            visit(fid, {"X-Workspace-Token": token, **label})
            assert seen[-1] == expected
    uid = db.scalar(select(User.id).where(User.email == "mia@acme.test"))
    visit(fid, _bearer("mia", workspace))
    other = client.post("/v1/workspaces", json={"name": "Other", "agent_name": "other", "creator_email": "mia@acme.test"}).json()["data"]
    second = _add(db, {"id": other["workspaceId"]}, "shared.mp4", "mia", "public", "video/mp4")
    visit(second, _bearer("mia"))
    assert seen[-2:] == [("user", uid)] * 2


def test_same_size_edit_after_rename_replaces_cached_poster(client, workspace, people, db, clip, monkeypatch):
    import hashlib
    from app.services import video_poster as vp
    from tests.test_file_move import _move
    fid, data, _store = clip
    path = f"/v1/files/{fid}/poster"
    decode = Mock(side_effect=lambda src, deadline: b"\xff\xd8" + hashlib.sha256(src.read()).digest())
    monkeypatch.setattr(vp, "_decode", decode)
    def still():
        return client.get(path, headers=_bearer("mia")).json()["data"]["image"]
    original = still()
    first_key = db.get(FileRecord, fid).storage_key
    assert original and still() == original
    assert _move(client, workspace, "mia", fid, "clip.md").status_code == 200
    changed = client.put(f"/v1/files/{fid}/content", headers=_bearer("mia"), json={"network": workspace["id"], "content": "a" * len(data)})
    assert changed.status_code == 200 and changed.json()["data"]["size"] == len(data)
    db.expire_all()
    assert db.get(FileRecord, fid).storage_key != first_key
    assert _move(client, workspace, "mia", fid, "clip.mp4").status_code == 200
    fresh = still()
    assert fresh and fresh != original and still() == fresh
    assert decode.call_count == 2
