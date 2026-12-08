"""Test the public copy adapter using the file store instead of the HTTP stack."""

from types import SimpleNamespace

import pytest

from app.business.public_shares import PublicLinkIdentity, ShareSnapshot
from app.infrastructure.postgres import public_shares as artifacts
from app.storage import LocalFileStore


@pytest.fixture(autouse=True)
def setup_database():
    """The object copy adapter does not use the database."""


@pytest.mark.parametrize("title,body", [("..", b"x"), ("报告" * 120, b"y")], ids=["dot-dot", "long-unicode"])
def test_knowledge_snapshot_can_be_written_with_odd_titles(monkeypatch, tmp_path, title, body):
    """PublicCopies.write_snapshot uses a readable object key for both titles."""
    store = LocalFileStore(str(tmp_path))
    monkeypatch.setattr(artifacts, "get_file_store", lambda: store)
    link = PublicLinkIdentity("link", "workspace", "knowledge", "report", "token")
    snapshot = ShareSnapshot(title, "text/markdown", body, [], None)

    keys = artifacts.StoredPublicCopies().write_snapshot(link, snapshot)

    assert store.read(keys.content) == body


def test_missing_storage_objects_return_no_copy(monkeypatch):
    """PublicCopies.read_snapshot treats the store's NoSuchKey like a missing copy."""
    def missing_object(key):
        raise RuntimeError("NoSuchKey")

    monkeypatch.setattr(artifacts, "get_file_store", lambda: SimpleNamespace(read=missing_object))
    assert artifacts.StoredPublicCopies().read_snapshot("snapshot") is None
