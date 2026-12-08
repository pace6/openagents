"""Shared setup for the Files characterization (#139 track B).

Every Files characterization reaches the store and the event stream through
these helpers, so a push that moves the store or the recorder changes one place.
"""

import re
import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import event, select, text

from app import storage
from app.models import EventRecord, FileRecord, PublicShare
from app.storage import LocalFileStore

FILE_EVENTS = (
    "workspace.file.uploaded", "workspace.file.updated", "workspace.file.deleted", "workspace.file.restored",
    "workspace.folder.created", "workspace.folder.renamed", "workspace.folder.deleted", "workspace.trash.purged",
)

# Oldest first. Mia reads her own files, the public files and the grant for q4.
FILE_LAYOUT = (
    ("Reports/q1.md", "human:mia@issue.test", "public"),
    ("Reports/q2.md", "human:ben@issue.test", "private"),
    ("Reports/q3.md", "human:mia@issue.test", "private"),
    ("Reports/deep/q4.md", "human:ben@issue.test", "private"),
    ("Reports/deep/.keep", "human:ben@issue.test", "public"),
    ("notes.md", "human:ben@issue.test", "public"),
    ("ben.md", "human:ben@issue.test", "private"),
    ("bot.md", "openagents:agent-alpha", "private"),
)


def request_move(client, workspace, headers, file_id, path):
    return client.post(f"/v1/files/{file_id}/move", headers=headers,
                       json={"network": workspace["id"], "path": path})


def visible_file_record(db, workspace, filename, person, visibility, content_type="text/plain"):
    file_id = str(uuid.uuid4())
    email = f"human:{person}@acme.test"
    key = f"{workspace['id']}/{file_id}/{filename.rsplit('/', 1)[-1]}"
    db.add(FileRecord(id=file_id, workspace_id=workspace["id"], filename=filename, content_type=content_type,
                      size=3, storage_key=key, uploaded_by=email, owner=email, visibility=visibility, status="active"))
    db.commit()
    return file_id


@pytest.fixture(autouse=True)
def outside_world(monkeypatch):
    """Only what leaves this machine is replaced: a push to a person's devices.

    Workflow, Watch follow-ups, hosted bot invocations and the Slack relay's
    decision still run, on the test database; a test that wakes a hosted bot
    replaces that bot's own transport. Returns the pushes that would have gone out.
    """
    from app.services import push

    pushed = []
    monkeypatch.setattr(push, "send_to_devices",
                        lambda devices, alert, data, db=None: pushed.append((devices, alert, data)) or [])
    return pushed


def observed(model, key):
    """The row as another connection sees it: only what was committed."""
    from app.database import SessionLocal

    with SessionLocal() as other:
        found = other.get(model, key)
        if found is not None:
            other.expunge(found)
        return found


def committed_file_events(ws):
    """(type, payload) of every file, folder and trash event another connection sees, oldest first."""
    from app.database import SessionLocal

    with SessionLocal() as other:
        rows = other.scalars(select(EventRecord).where(
            EventRecord.network_id == ws["id"], EventRecord.type.in_(FILE_EVENTS),
        ).order_by(EventRecord.timestamp, EventRecord.id)).all()
        return [(r.type, r.payload) for r in rows]


_WRITE = re.compile(r'^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+"?(\w+)"?', re.I)


@contextmanager
def at_each_write(tables, look):
    """Call `look(table)` right after each statement that writes one of `tables`.

    The statement has run in the request's transaction and nothing has committed
    it yet, so whatever `look` reads through another connection (observed) is
    what was committed before that write. Yields the list of `look`'s results.
    """
    from app.database import SessionLocal

    engine = SessionLocal.kw["bind"]
    seen = []

    def hook(conn, cursor, statement, parameters, context, executemany):
        written = _WRITE.match(statement)
        if written and written.group(1).lower() in tables:
            seen.append(look(written.group(1).lower()))

    event.listen(engine, "after_cursor_execute", hook)
    try:
        yield seen
    finally:
        event.remove(engine, "after_cursor_execute", hook)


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
    monkeypatch.setattr("app.infrastructure.file_download.safe_fetch", AsyncMock(return_value=result))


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


def refuse_writes(db, table, operation, when=None):
    """Make the database refuse every `operation` (INSERT, UPDATE or DELETE) on `table`,
    or only the rows `when` (an SQL condition on NEW or OLD) holds for."""
    condition = f"WHEN {when}" if when else ""
    db.execute(text(f"""
        CREATE TRIGGER refused_{table}_{operation.lower()} BEFORE {operation} ON {table} {condition}
        BEGIN SELECT RAISE(ABORT, 'test database refused the write'); END
    """))
    db.commit()
