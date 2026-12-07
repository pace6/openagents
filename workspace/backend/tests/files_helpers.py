"""Shared setup for the Files characterization (#139 track B).

Every Files characterization reaches the store and the event stream through
these helpers, so a push that moves the store or the recorder changes one place.
"""

import uuid

import pytest
from sqlalchemy import select, text

from app import storage
from app.models import EventRecord, FileRecord, PublicShare
from app.storage import LocalFileStore

FILE_EVENTS = (
    "workspace.file.uploaded", "workspace.file.updated", "workspace.file.deleted", "workspace.file.restored",
    "workspace.folder.created", "workspace.folder.renamed", "workspace.folder.deleted", "workspace.trash.purged",
)


@pytest.fixture
def store(monkeypatch, tmp_path):
    """The Workspace's file store, on a directory this test can look into."""
    local = LocalFileStore(str(tmp_path / "files"))
    monkeypatch.setattr(storage, "_store", local)
    return local


def fake_download(monkeypatch, content, content_type, url="https://example.com/r/plan.pdf"):
    """The URL download answers `content` without leaving this machine."""
    from unittest.mock import AsyncMock

    from app.net_security import SafeFetchResult
    result = SafeFetchResult(content=content, status_code=200, headers={"content-type": content_type},
                             final_url=url, truncated=False)
    monkeypatch.setattr("app.services.files_write.safe_fetch", AsyncMock(return_value=result))


def add_file(db, ws, store, filename, owner, visibility, data=b"abc", content_type="text/markdown",
             channel_name=None, status="active"):
    """A file record and its stored content, as an earlier upload left them."""
    fid = str(uuid.uuid4())
    key = store.save(ws["id"], fid, filename.rsplit("/", 1)[-1], data)
    db.add(FileRecord(id=fid, workspace_id=ws["id"], filename=filename, content_type=content_type,
                      size=len(data), storage_key=key, uploaded_by=owner, owner=owner, visibility=visibility,
                      channel_name=channel_name, status=status))
    db.commit()
    return fid


def row(db, fid):
    db.expire_all()
    return db.get(FileRecord, fid)


def file_events(db, ws):
    """(type, source, target, payload) of every file, folder and trash event, oldest first."""
    db.expire_all()
    rows = db.scalars(select(EventRecord).where(
        EventRecord.network_id == ws["id"], EventRecord.type.in_(FILE_EVENTS),
    ).order_by(EventRecord.timestamp, EventRecord.id)).all()
    return [(r.type, r.source, r.target, r.payload) for r in rows]


def event_types(db, ws):
    return [kind for kind, *_ in file_events(db, ws)]


def public_link(db, ws, fid):
    """An unrevoked public link to the file, as sharing it leaves one."""
    link = PublicShare(workspace_id=ws["id"], resource_kind="file", resource_id=fid, token=uuid.uuid4().hex,
                       created_by="human:owner@issue.test", title="shared", storage_key="snapshot")
    db.add(link)
    db.commit()
    return link.id


def link_revoked(db, link_id):
    db.expire_all()
    return db.get(PublicShare, link_id).revoked_at is not None


def refuse_writes(db, table, operation):
    """Make the database refuse every `operation` (INSERT, UPDATE or DELETE) on `table`."""
    db.execute(text(f"""
        CREATE TRIGGER refused_{table}_{operation.lower()} BEFORE {operation} ON {table}
        BEGIN SELECT RAISE(ABORT, 'test database refused the write'); END
    """))
    db.commit()
