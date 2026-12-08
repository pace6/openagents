"""Files driven ports that need the object store without a database."""

import asyncio
from types import SimpleNamespace

import pytest

from app import storage
from app.infrastructure.file_storage import StoredFileContent


@pytest.fixture
def setup_database():
    """These tests exercise only the storage port."""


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
