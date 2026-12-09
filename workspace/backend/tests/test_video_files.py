"""Authenticated progressive downloads and the media tab used by the phone player."""
from io import BytesIO
import sys
import uuid
from unittest.mock import Mock

import pytest

from app import storage
from app.models import FileRecord
from app.storage import FallbackFileStore, LocalFileStore, S3FileStore
from tests.test_shared_in_chat import _get, _say
from tests.test_visibility import _bearer, _create_thread, people, no_push  # noqa: F401


def _add(db, ws, filename, owner, visibility, content_type="text/plain"):
    fid = str(uuid.uuid4())
    db.add(FileRecord(
        id=fid, workspace_id=ws["id"], filename=filename, content_type=content_type, size=3,
        storage_key=f"{ws['id']}/{fid}/{filename.rsplit('/', 1)[-1]}",
        uploaded_by=f"human:{owner}@acme.test", owner=f"human:{owner}@acme.test",
        visibility=visibility, status="active",
    ))
    db.commit()
    return fid


@pytest.fixture
def clip(db, workspace, people, tmp_path, monkeypatch):
    store = LocalFileStore(tmp_path)
    data = bytes(range(256)) * 4096
    fid = _add(db, workspace, "clip.mp4", "mia", "private", "video/mp4")
    row = db.get(FileRecord, fid)
    row.size = len(data)
    row.storage_key = store.save(workspace["id"], fid, "clip.mp4", data)
    db.commit()
    # The download and the poster read their bytes through Files (infrastructure/file_storage.py).
    monkeypatch.setattr(storage, "get_file_store", lambda: store)
    monkeypatch.setattr(store, "read", lambda *a: pytest.fail("video downloaded into memory before playback"))
    return fid, data, store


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


@pytest.mark.smoke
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


@pytest.mark.smoke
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


@pytest.mark.smoke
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
