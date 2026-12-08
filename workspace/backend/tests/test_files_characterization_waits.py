"""Files request timing with memory ports and the assistant-note delivery seam."""

import asyncio
import base64
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app import storage
from app.boundary import files as file_boundary, owned_change_recording
from app.models import DeviceToken, EventRecord, FileRecord, Workspace
from app.services import notify, push
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.test_assistant_notes import _agent, _inbox, _note, local_files, scene  # noqa: F401
from tests.test_files_characterization_doors import live_scene  # noqa: F401
from tests.test_file_boundaries import add_file, file_http, grok_files_http  # noqa: F401
from tests.test_grokbot import quiet_side_effects, session_secret  # noqa: F401

# -- A in its save, then B -------------------------------------------------------------

class HeldStore:
    """The Workspace's file store, whose first save (request A's) waits in the store until an
    independent thread releases it.

    That thread first submits request B to the event loop A runs on, and records that it did
    so before it releases A. It then waits up to one second for the loop to start B. A save
    that holds the loop keeps the loop from starting B, and the thread releases A after that
    second. A save that lets the loop run lets the loop start B, and the thread then releases A
    as soon as B has its reply, else after two more seconds. B records, when the loop starts
    it, whether A's save was still held."""

    def __init__(self, save):
        self.original_save = save
        self.saves = 0
        self.released = threading.Event()
        self.submit = None                      # submits B to A's loop; returns B's future
        self.b = None                           # B's future, once submitted
        self.b_submitted_while_a_held = None
        self.b_started = threading.Event()
        self.b_started_while_a_held = None
        self.b_done = threading.Event()
        self._lock = threading.Lock()

    def _release(self):
        self.b = self.submit()
        self.b_submitted_while_a_held = not self.released.is_set()
        if self.b_started.wait(1):
            self.b_done.wait(2)
        self.released.set()

    def save(self, *args, **kwargs):
        with self._lock:
            self.saves += 1
            first = self.saves == 1
        if first:
            threading.Thread(target=self._release, name="release-held-save", daemon=True).start()
            if not self.released.wait(10):
                raise RuntimeError("the held save was never released")
        return self.original_save(*args, **kwargs)


@pytest.fixture
def hold(monkeypatch):
    """Hold the content port's first synchronous save."""
    def held(world):
        wrapped = HeldStore(world.opened_content.store_now)
        monkeypatch.setattr(world.opened_content, "store_now", wrapped.save)
        return wrapped
    return held


def a_then_b(app, held, first, second):
    """(A's reply, B's reply). A is sent first. Once A is in its save, the held store's
    independent thread submits B to A's event loop (see HeldStore)."""
    async def run():
        loop = asyncio.get_running_loop()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            async def b():
                held.b_started_while_a_held = not held.released.is_set()
                held.b_started.set()
                try:
                    return await second(http)
                finally:
                    held.b_done.set()

            held.submit = lambda: asyncio.run_coroutine_threadsafe(b(), loop)
            a = await first(http)
            assert held.b is not None, "A never entered its save, so B was never submitted"
            return a, await asyncio.wrap_future(held.b)
    return asyncio.run(run())


def assert_b_waited_for_a(held):
    """B was submitted while A's save was held, and the loop started B only after A's save
    returned: the held save keeps the loop, so B checks the name after A's record."""
    assert held.b_submitted_while_a_held is True
    assert held.b_started_while_a_held is False


def test_rest_folder_creation_keeps_the_loop_during_its_save(file_http, integration_app, hold):
    world = file_http
    held = hold(world)

    def make(http):
        return http.post("/v1/files/folders", headers=world.signed, json={"network": world.workspace, "path": "Race"})

    a, b = a_then_b(integration_app, held, make, make)
    assert (a.status_code, b.status_code) == (200, 400), (a.text, b.text)
    assert b.json()["message"] == 'Folder "Race" already exists'
    assert held.saves == 1
    (keep,) = world.records.values()
    assert (keep.filename, keep.status, keep.owner) == ("Race/.keep", "active", "human:mia@issue.test")
    assert [(e.type, e.payload["path"]) for e in world.events] == [("workspace.folder.created", "Race")]
    assert_b_waited_for_a(held)


def _tool(world, name, arguments):
    async def call(http):
        reply = await http.post("/v1/mcp/grok", **world.grok_request(name, **arguments))
        assert reply.status_code == 200, reply.text
        return reply.json()["result"]
    return call


def _said(result):
    return result["content"][0]["text"]


def test_grok_folder_creation_keeps_the_loop_during_its_save(grok_files_http, integration_app, hold):
    world, _ = grok_files_http
    held = hold(world)
    make = _tool(world, "workspace_manage_files", {"action": "create_folder", "path": "Plans"})

    a, b = a_then_b(integration_app, held, make, make)
    assert (a["isError"], _said(a)) == (False, "Made the folder Plans.")
    assert (b["isError"], _said(b)) == (True, 'Refused: Folder "Plans" already exists')
    assert held.saves == 1
    (keep,) = world.records.values()
    assert (keep.filename, keep.status) == ("Plans/.keep", "active")
    assert [(e.type, e.payload["path"]) for e in world.events] == [("workspace.folder.created", "Plans")]
    assert_b_waited_for_a(held)


def _file_id(answer):
    return _said(answer).split("file_id ", 1)[1].split(".", 1)[0]


def test_grok_upload_keeps_the_loop_and_numbers_the_next_upload(grok_files_http, integration_app, hold):
    world, _ = grok_files_http
    add_file(world, "q3", "Reports/q3.md", "text/markdown", b"Revenue up 12%.")
    held = hold(world)

    def upload(text):
        return _tool(world, "workspace_upload_file", {"folder": "Reports", "name": "race.md", "text": text})

    a, b = a_then_b(integration_app, held, upload("from A"), upload("from B!"))
    assert (a["isError"], b["isError"]) == (False, False), (a, b)
    assert _said(a).startswith("Saved Reports/race.md, 6 B, text/markdown: file_id ")
    assert _said(b).startswith('Saved Reports/race (2).md ("race.md" was taken), 7 B, text/markdown: file_id ')
    assert held.saves == 2
    a_id, b_id = _file_id(a), _file_id(b)
    # Each reply names its own row, holding its own bytes, and its own event.
    for file_id, path, data in ((a_id, "Reports/race.md", b"from A"), (b_id, "Reports/race (2).md", b"from B!")):
        row = world.records[file_id]
        assert (row.filename, row.status, world.content[row.storage_key]) == (path, "active", data)
    # Every upload event, counted: one each, no repeat.
    uploaded = sorted((e.payload["file_id"], e.payload["filename"])
                      for e in world.events if e.type == "workspace.file.uploaded")
    assert uploaded == sorted([(a_id, "Reports/race.md"), (b_id, "Reports/race (2).md")])
    assert_b_waited_for_a(held)


# -- the shared Workspace credential, rotated between events --------------------------

def test_file_batch_trash_and_restore_reread_the_shared_credential_for_every_receipt(file_http, monkeypatch):
    world = file_http
    mia = world.signed
    ws = world.workspace

    @contextmanager
    def rotate_after_record(db, workspace_id):
        workspace = db.get(Workspace, workspace_id)
        yield
        workspace.password_hash = f"receipt-rotation-{len(world.events)}"

    monkeypatch.setattr(file_boundary, "record_file_change", owned_change_recording.record_file_change)
    monkeypatch.setattr(owned_change_recording, "_files", SimpleNamespace(record_file_change=world.events.append))
    monkeypatch.setattr(owned_change_recording, "_open_scope", rotate_after_record)
    batch = world.client.post("/v1/files/upload", headers=mia, data={"network": ws, "path": ""},
                              files=[("files", ("a.md", b"a", "text/markdown")), ("files", ("b.md", b"b", "text/markdown"))])
    assert batch.status_code == 200, batch.text
    uploaded = [event for event in world.events if event.type == "workspace.file.uploaded"]
    assert sorted(e.payload["filename"] for e in uploaded) == ["a.md", "b.md"]
    ids = [e.payload["file_id"] for e in uploaded]
    world.access.acts["mia@issue.test"] = set(ids)
    trashed = saved(world.client.post("/v1/files/trash", headers=mia, json={"network": ws, "file_ids": ids}))
    assert len(trashed["entries"]) == 2
    restored = saved(world.client.post("/v1/files/trash/restore", headers=mia, json={
        "network": ws, "trash_ids": [e["trash_id"] for e in trashed["entries"]]}))
    assert len(restored["entries"]) == 2
    assert [event.type for event in world.events] == [
        "workspace.file.uploaded", "workspace.file.uploaded",
        "workspace.file.deleted", "workspace.file.deleted",
        "workspace.file.restored", "workspace.file.restored",
    ]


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


class _InlineThread:
    """A thread whose target runs when it is started, on the starting thread."""

    def __init__(self, *, target, args=(), kwargs=None, **_options):
        self._run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self._run()


@pytest.mark.smoke
@pytest.mark.parametrize("transport", ["base64", "from_url"])
def test_a_single_uploads_reply_keeps_its_own_name_and_size_when_the_file_moves_during_the_post(
        live_scene, client, db, local_files, monkeypatch, transport):
    from app.database import SessionLocal

    scene = live_scene
    db.add(DeviceToken(workspace_id=scene.wid, user_email="owner@demo.test", device_type="android",
                       fcm_token="owner-test-device"))
    db.commit()
    assert _note(client, scene).status_code == 200
    (note,) = _inbox(client, scene)
    room = note["target"][8:]
    # The real follow-ups run: the post's fanout files the owner's DM notification, whose push
    # runs on the fanout's own thread here, so the push transport is reached while the upload
    # waits for the fanout.
    monkeypatch.setattr(notify, "threading", SimpleNamespace(Thread=_InlineThread))
    at_the_push = []
    competing = []
    original, edited = b"Private file", "Private file, edited by another request"

    def push_transport(devices, alert, data, db=None):
        with SessionLocal() as other:
            posts = other.scalars(select(EventRecord).where(
                EventRecord.network_id == scene.wid, EventRecord.type == "workspace.message.posted")).all()
            attached = [a.get("file_id") for p in posts for a in ((p.payload or {}).get("attachments") or [])]
            record = other.scalars(select(FileRecord).where(FileRecord.workspace_id == scene.wid)).one()
            at_the_push.append((attached, record.id, record.filename, record.size))
        # Other requests replace the file's content and move it while the upload still waits.
        # Their replies are checked after the upload: the notification thread swallows an
        # assertion raised here.
        competing.append(client.put(f"/v1/files/{record.id}/content", headers=_agent(scene),
                                    json={"network": scene.wid, "content": edited}))
        competing.append(client.post(f"/v1/files/{record.id}/move", headers=_agent(scene),
                                     json={"network": scene.wid, "path": "moved.md"}))
        return []

    monkeypatch.setattr(push, "send_to_devices", push_transport)
    fields = {"network": scene.wid, "source": "openagents:connector", "channel_name": room, "post_to_channel": True}
    if transport == "from_url":
        _download_answers(monkeypatch, (original, "text/markdown", "note.md"))
        reply = client.post("/v1/files/from_url", headers=_agent(scene),
                            json={**fields, "url": "https://example.test/file"})
    else:
        reply = client.post("/v1/files/base64", headers=_agent(scene), json={
            **fields, "filename": "note.md", "content_type": "text/markdown",
            "content_base64": base64.b64encode(original).decode()})
    data = saved(reply)
    replaced, moved = competing
    assert (replaced.status_code, moved.status_code) == (200, 200), (replaced.text, moved.text)
    ((attached, file_id, name, size),) = at_the_push
    # The post that carries the file had committed when its push was sent.
    assert data["posted_to_channel"] is True and file_id == data["id"] and file_id in attached
    assert name.endswith("/note.md") and size == len(original)
    assert (data["filename"], data["size"], data["content_type"]) == (name, len(original), "text/markdown")
    db.expire_all()
    row = db.get(FileRecord, data["id"])
    # The stored file changed name and size; the reply kept the upload's own.
    assert (row.filename, row.size) == ("moved.md", len(edited.encode()))
    assert storage.get_file_store().read(row.storage_key) == edited.encode()
