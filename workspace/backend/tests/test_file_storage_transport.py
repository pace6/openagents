"""Files driven ports that need the object store without a database."""

import asyncio
import hashlib
from collections import OrderedDict
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import storage
from app.business.files import FileRejected
from app.infrastructure.file_download import UrlFileDownloads
from app.infrastructure.file_storage import StoredFileContent
from tests.files_helpers import fake_download


@pytest.fixture
def setup_database():
    """These tests exercise only the storage port."""


def test_url_download_keeps_pdf_bytes_and_refuses_a_web_page(monkeypatch):
    """FileDownloads.fetch distinguishes the PDF from a successful HTML download."""
    url = "https://example.com/r/plan.pdf"
    fake_download(monkeypatch, b"%PDF-1.7", "application/pdf")
    assert asyncio.run(UrlFileDownloads().fetch(url)) == (b"%PDF-1.7", "application/pdf", "plan.pdf")
    page = "https://example.com/"
    fake_download(monkeypatch, b"<html>", "text/html", url=page)
    with pytest.raises(FileRejected, match="URL returned a web page, not a downloadable file"):
        asyncio.run(UrlFileDownloads().fetch(page))


def test_stored_file_content_open_reads_the_span_and_refuses_the_wrong_size(tmp_path, monkeypatch):
    """FileContent.open seeks to the start and checks the declared size of a local object."""
    store = storage.LocalFileStore(tmp_path)
    data = bytes(range(20))
    key = store.save("workspace-a", "record-a", "file.html", data)
    file = SimpleNamespace(storage_key=key, size=len(data))
    monkeypatch.setattr(storage, "get_file_store", lambda: store)
    monkeypatch.setattr(store, "read", lambda *_: pytest.fail("The streaming port loaded the whole object"))

    content = StoredFileContent()
    with content.open(file, (2, 5)) as body:
        assert body.tell() == 2 and body.read(4) == data[2:6]
    file.size += 100
    with pytest.raises(storage.StoredSizeMismatch):
        content.open(file, (2, 5))


def test_stored_file_content_drop_removes_the_losing_edit_object(tmp_path, monkeypatch):
    """FileContent.drop removes the selected edit without affecting the winner's bytes."""
    store = storage.LocalFileStore(tmp_path)
    monkeypatch.setattr(storage, "get_file_store", lambda: store)
    winner = store.save("workspace", "shared", "revision-fast", b"fast")
    loser = store.save("workspace", "shared", "revision-slow", b"slow")

    asyncio.run(StoredFileContent().drop(loser))

    assert store.read(winner) == b"fast"
    assert not store.exists(loser)


def test_stored_file_content_open_passes_the_span_and_preserves_the_s3_body(monkeypatch):
    """FileContent.open requests the chosen video span without reading the whole object."""
    data = bytes(range(256)) * 4096
    key = "workspace/clip/clip.mp4"
    body = BytesIO(data)
    store = object.__new__(storage.S3FileStore)
    store.s3, store.bucket = Mock(), "video"
    store.s3.get_object.return_value = {"Body": body, "ContentRange": f"bytes 0-{len(data)-1}/{len(data)}"}
    monkeypatch.setattr(storage, "get_file_store", lambda: store)

    with StoredFileContent().open(SimpleNamespace(storage_key=key, size=len(data)), (0, len(data)-1)) as opened:
        assert opened is body
        store.s3.get_object.assert_called_once_with(Bucket="video", Key=key, Range=f"bytes=0-{len(data)-1}")


def test_stored_file_poster_cache_uses_the_storage_key_for_same_size_edits(tmp_path, monkeypatch):
    """FileContent.poster caches the video by its stored revision, including same-size replacements."""
    from app.services import poster_sample, video_poster

    store = storage.LocalFileStore(tmp_path)
    data = bytes(range(256)) * 4096
    old = store.save("workspace", "clip", "clip.mp4", data)
    revised = store.save("workspace", "clip", "revised.md", b"a" * len(data))
    saved = {}
    monkeypatch.setattr(storage, "get_file_store", lambda: store)
    monkeypatch.setattr(video_poster, "_stills", OrderedDict())
    monkeypatch.setattr(video_poster.cache, "get_bytes", saved.get)
    monkeypatch.setattr(video_poster.cache, "set_bytes", lambda key, value, _ttl: saved.update({key: value}))
    monkeypatch.setattr(video_poster, "_sample", lambda store, key, size, out, _: poster_sample.write_sample(store, key, size, out))
    decode = Mock(side_effect=lambda source, _deadline: b"\xff\xd8" + hashlib.sha256(source.read()).digest())
    monkeypatch.setattr(video_poster, "_decode", decode)

    content = StoredFileContent()
    user = ("user", "mia")
    first = content.poster("clip", old, len(data), user)
    assert first and content.poster("clip", old, len(data), user) == first
    fresh = content.poster("clip", revised, len(data), user)
    assert fresh and fresh != first and content.poster("clip", revised, len(data), user) == fresh
    assert decode.call_count == 2
