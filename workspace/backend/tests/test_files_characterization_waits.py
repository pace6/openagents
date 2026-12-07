"""Characterizations of Files writes around their waits (#139 track B, push 3, fix round 1).

Each pin runs production requests through the app on one event loop, each with its
own database session, and pins what the base does while one request waits:

- a save that holds the event loop, so a second request for the same name runs only
  after the first has written its record (REST folder creation, the bot's
  create_folder and the bot's upload, through the async context tool);
- the shared Workspace credential read again for each event of a bearer-only batch,
  trash or restore, when it is rotated after an earlier event's commit;
- a single upload's reply carrying the upload's own name and size, when the file is
  moved while the reply waits for its assistant-note post.
"""

import asyncio
import base64
import threading
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from app import storage
from app.models import EventRecord, FileRecord, Workspace
from app.services import grokbot_agent as grok
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.files_helpers import FILE_EVENTS, add_file, outside_world, store  # noqa: F401
from tests.test_assistant_notes import _agent, _assignment, _note, local_files, scene  # noqa: F401
from tests.test_bot_files import _setup_files
from tests.test_grokbot import quiet_side_effects, session_secret  # noqa: F401


# -- one loop, two requests ------------------------------------------------------------

class HeldStore:
    """The Workspace's file store, whose first save waits until an independent thread
    releases it, half a second after the save began."""

    def __init__(self, store):
        self.store = store
        self.saves = 0
        self.released = threading.Event()
        self._lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.store, name)

    def save(self, *args, **kwargs):
        with self._lock:
            self.saves += 1
            first = self.saves == 1
        if first:
            threading.Timer(0.5, self.released.set).start()
            if not self.released.wait(5):
                raise RuntimeError("the held save was never released")
        return self.store.save(*args, **kwargs)


@pytest.fixture
def hold(monkeypatch):
    """Hold the next first save: wraps the store in place from that point on."""
    def held():
        wrapped = HeldStore(storage.get_file_store())
        monkeypatch.setattr(storage, "_store", wrapped)
        return wrapped
    return held


def at_once(app, first, second):
    """Both requests on one event loop: `first` sent, then `second`, both in flight together."""
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            return await asyncio.gather(first(http), second(http))
    return asyncio.run(run())


def active(db, ws, filename):
    db.expire_all()
    return db.scalar(select(func.count()).select_from(FileRecord).where(
        FileRecord.workspace_id == ws["id"], FileRecord.filename == filename, FileRecord.status == "active"))


def events_of(db, ws, kind):
    db.expire_all()
    return db.scalars(select(EventRecord).where(EventRecord.network_id == ws["id"], EventRecord.type == kind)).all()


def test_two_requests_for_one_new_folder_make_it_once(integration_app, db, workspace, store, hold, sign_in):
    mia = sign_in(workspace, "mia")
    held = hold()

    def make(http):
        return http.post("/v1/files/folders", headers=mia, json={"network": workspace["id"], "path": "Race"})

    replies = at_once(integration_app, make, make)
    # The held save keeps the loop: the other request checks the name after the record is written.
    assert sorted(r.status_code for r in replies) == [200, 400]
    refused = next(r for r in replies if r.status_code == 400)
    assert refused.json()["message"] == 'Folder "Race" already exists'
    assert held.saves == 1
    assert active(db, workspace, "Race/.keep") == 1
    assert [e.payload["path"] for e in events_of(db, workspace, "workspace.folder.created")] == ["Race"]


def _tool(key, name, arguments):
    async def call(http):
        reply = await http.post("/v1/mcp/grok", headers={grok.KEY_HEADER: key}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        assert reply.status_code == 200, reply.text
        return reply.json()["result"]
    return call


def test_two_bot_calls_for_one_new_folder_make_it_once(integration_app, client, db, workspace, monkeypatch, hold):
    _, ref, key = _setup_files(client, workspace, db, monkeypatch)
    held = hold()
    make = _tool(key, "workspace_manage_files", {"reference": ref, "action": "create_folder", "path": "Plans"})

    results = at_once(integration_app, make, make)
    assert sorted(r["isError"] for r in results) == [False, True]
    refused = next(r for r in results if r["isError"])
    assert refused["content"][0]["text"] == 'Refused: Folder "Plans" already exists'
    assert held.saves == 1
    assert active(db, workspace, "Plans/.keep") == 1
    assert len(events_of(db, workspace, "workspace.folder.created")) == 1


def test_two_bot_uploads_of_one_name_take_two_free_names(integration_app, client, db, workspace, monkeypatch, hold):
    _, ref, key = _setup_files(client, workspace, db, monkeypatch)
    held = hold()
    upload = _tool(key, "workspace_upload_file", {"reference": ref, "folder": "Reports", "name": "race.md", "text": "x"})

    results = at_once(integration_app, upload, upload)
    assert [r["isError"] for r in results] == [False, False], results
    assert held.saves == 2
    assert (active(db, workspace, "Reports/race.md"), active(db, workspace, "Reports/race (2).md")) == (1, 1)
    assert sorted(e.payload["filename"] for e in events_of(db, workspace, "workspace.file.uploaded")) == [
        "Reports/race (2).md", "Reports/race.md"]


# -- the shared Workspace credential, rotated between events --------------------------

@contextmanager
def rotated_after_each_event(ws):
    """After each commit that added a file event, another connection gives the Workspace a
    new shared credential. Yields the credentials it set, oldest first."""
    from app.database import SessionLocal

    engine = SessionLocal.kw["bind"]
    rotations = []
    seen = [None]

    def count():
        with engine.connect() as other:
            return other.scalar(select(func.count()).select_from(EventRecord).where(
                EventRecord.network_id == ws["id"], EventRecord.type.in_(FILE_EVENTS)))

    def rotate(session):
        now = count()
        if seen[0] is not None and now > seen[0]:
            token = f"rotated-{uuid.uuid4().hex}"
            with engine.begin() as other:
                other.execute(update(Workspace).where(Workspace.id == ws["id"]).values(password_hash=token))
            rotations.append(token)
        seen[0] = now

    seen[0] = count()
    event.listen(Session, "after_commit", rotate)
    try:
        yield rotations
    finally:
        event.remove(Session, "after_commit", rotate)


def test_a_bearer_only_batch_trash_and_restore_record_every_event_across_a_rotation(
        client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    ws = workspace["id"]

    with rotated_after_each_event(workspace) as rotations:
        batch = client.post("/v1/files/upload", headers=mia, data={"network": ws, "path": ""},
                            files=[("files", ("a.md", b"a", "text/markdown")), ("files", ("b.md", b"b", "text/markdown"))])
    assert batch.status_code == 200, batch.text
    assert len(rotations) == 2
    uploaded = events_of(db, workspace, "workspace.file.uploaded")
    assert sorted(e.payload["filename"] for e in uploaded) == ["a.md", "b.md"]
    ids = [e.payload["file_id"] for e in uploaded]

    with rotated_after_each_event(workspace) as rotations:
        trashed = saved(client.post("/v1/files/trash", headers=mia, json={"network": ws, "file_ids": ids}))
    assert len(rotations) == 2 and len(trashed["entries"]) == 2
    assert len(events_of(db, workspace, "workspace.file.deleted")) == 2

    with rotated_after_each_event(workspace) as rotations:
        restored = saved(client.post("/v1/files/trash/restore", headers=mia, json={
            "network": ws, "trash_ids": [e["trash_id"] for e in trashed["entries"]]}))
    assert len(rotations) == 2 and len(restored["entries"]) == 2
    assert len(events_of(db, workspace, "workspace.file.restored")) == 2


# -- a single upload's reply, while its post waits ------------------------------------

def _download_answers(monkeypatch, answer):
    """The URL download answers `answer` without leaving this machine. The download is
    services/files_write.fetch_url at the base and infrastructure/file_download.fetch_url
    from push 3 on, so this pin runs unchanged on both."""
    import importlib

    patched = 0
    for name in ("app.infrastructure.file_download", "app.services.files_write"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        if hasattr(module, "fetch_url"):
            monkeypatch.setattr(module, "fetch_url", AsyncMock(return_value=answer))
            patched += 1
    assert patched == 1

@pytest.mark.parametrize("transport", ["base64", "from_url"])
def test_a_single_uploads_reply_keeps_its_own_name_and_size_when_the_file_moves_during_the_post(
        scene, client, db, local_files, monkeypatch, transport):
    from app.database import SessionLocal

    assert _note(client, scene).status_code == 200
    room = _assignment(scene)["target"][8:]
    moved = []

    def move_while_the_post_waits(*_args, **_kwargs):
        # Another request renames the file after the note's delivery committed (virtual_replies),
        # while the upload waits for the push.
        with SessionLocal() as other:
            record = other.scalars(select(FileRecord).where(FileRecord.workspace_id == scene.wid)).one()
            moved.append((record.filename, record.size))
            record.filename, record.size = "Elsewhere/moved.txt", 1
            other.commit()

    scene.push.side_effect = move_while_the_post_waits
    fields = {"network": scene.wid, "source": "openagents:connector", "channel_name": room, "post_to_channel": True}
    if transport == "from_url":
        _download_answers(monkeypatch, (b"Private file", "text/plain", "note.txt"))
        reply = client.post("/v1/files/from_url", headers=_agent(scene),
                            json={**fields, "url": "https://example.test/file"})
    else:
        reply = client.post("/v1/files/base64", headers=_agent(scene), json={
            **fields, "filename": "note.txt", "content_type": "text/plain",
            "content_base64": base64.b64encode(b"Private file").decode()})
    data = saved(reply)
    assert data["posted_to_channel"] is True and scene.push.call_count == 1
    ((name, size),) = moved
    assert (data["filename"], data["size"], data["content_type"]) == (name, len(b"Private file"), "text/plain")
    assert size == len(b"Private file") and name.endswith("/note.txt")
    db.expire_all()
    assert db.get(FileRecord, data["id"]).filename == "Elsewhere/moved.txt"
