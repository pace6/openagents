"""Authenticated progressive downloads and the media tab used by the phone player."""
from io import BytesIO
from unittest.mock import Mock

import pytest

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
    assert resp.headers["content-encoding"] == "identity"
    assert resp.headers["accept-ranges"] == "bytes" and resp.headers["content-type"] == "video/mp4"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-disposition"].startswith("attachment;")


def test_stream_full_and_invalid_then_check_access_first(client, clip, monkeypatch):
    fid, data, store = clip
    path = f"/v1/files/{fid}"
    for headers in ({}, {"Range": "bytes=0-1", "If-Range": '"stale"'}):
        response = client.get(path, headers={**_bearer("mia"), **headers})
        assert response.status_code == 200 and response.content == data
    monkeypatch.setattr(store, "open_stream", lambda *a: pytest.fail("storage touched"))
    for value in ("bytes=9999999-", "bytes=8-2", "bytes=-0"):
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
