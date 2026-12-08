"""PostgreSQL characterizations of the requests that compete with a publication while its
storage save waits (#139 track B, push 4).

A web project or live preview update locks its record (SELECT ... FOR UPDATE) before it reads
its stored title or stores the new content, and holds the lock until its commit. Request A's save,
or A's read of its stored title, is held in the store; request B is sent from another thread
while it is held, and is seen from another connection waiting on a lock in its SELECT ... FOR
UPDATE of the record while A is still held. Each update pin fails with the lock removed. These
pins read what was committed from another connection, and pin what 83434bd9 does:

- a competing update waits for A's commit, then reads the record A committed: a web project's
  stale revision is refused, a live preview's update wins and keeps A's title;
- a titleless live preview update holds the lock while it reads its stored title;
- a competing create takes no lock and does not wait: two projects of one title are both made.
"""

import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import storage
from app.models import FileRecord
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.files_helpers import file_events, outside_world, store  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_live_previews import URL
from tests.test_web_projects import body as project_body


@pytest.fixture
def http(integration_app):
    with_errors = TestClient(integration_app, raise_server_exceptions=False)
    try:
        yield with_errors
    finally:
        with_errors.close()


class Held:
    """The Workspace's file store, whose first call of `method` (request A's save, or A's read of
    its stored preview) waits until the test releases it."""

    def __init__(self, store, method):
        self.store = store
        self.method = method
        self.calls = {"save": 0, "read": 0}
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.store, name)

    def _call(self, name, *args, **kwargs):
        with self._lock:
            self.calls[name] += 1
            first = name == self.method and self.calls[name] == 1
        if first:
            self.entered.set()
            if not self.release.wait(30):
                raise RuntimeError(f"the held {name} was never released")
        return getattr(self.store, name)(*args, **kwargs)

    def save(self, *args, **kwargs):
        return self._call("save", *args, **kwargs)

    def read(self, *args, **kwargs):
        return self._call("read", *args, **kwargs)


def _sent(call):
    """`call` running on its own thread: (the thread, a dict that gets its "response")."""
    out = {}
    thread = threading.Thread(target=lambda: out.update(response=call()), daemon=True)
    thread.start()
    return thread, out


def _row_lock_waits(pg):
    """The other connections that wait on a lock in a SELECT ... FOR UPDATE of a file record."""
    with pg.connect() as other:
        return other.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()"
            " AND wait_event_type = 'Lock' AND query ILIKE '%FROM files%' AND query ILIKE '%FOR UPDATE%'"
        )).scalar()


def _seen_within(seconds, check):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def a_held_then_b(monkeypatch, store, pg, first, second, method="save"):
    """A is sent and held in its first `method` call; then B is sent. Returns (A's reply, B's
    reply, whether B was seen waiting on a file record's row lock while A was held, whether B
    finished while A was held, and the held store)."""
    held = Held(store, method)
    monkeypatch.setattr(storage, "_store", held)
    a_thread, a = _sent(first)
    assert held.entered.wait(10), f"A never reached its {method}"
    b_thread, b = _sent(second)
    b_blocked = _seen_within(10, lambda: _row_lock_waits(pg) == 1)
    b_done = _seen_within(0 if b_blocked else 10, lambda: not b_thread.is_alive())
    assert held.entered.is_set() and not held.release.is_set()
    held.release.set()
    a_thread.join(30)
    b_thread.join(30)
    assert not a_thread.is_alive() and not b_thread.is_alive()
    return a["response"], b["response"], b_blocked, b_done, held


def _committed(pg, fid):
    with Session(pg) as other:
        found = other.get(FileRecord, fid)
        other.expunge(found)
        return found


def _stored_keys(store):
    return {p.relative_to(store.base_dir).as_posix() for p in store.base_dir.rglob("*") if p.is_file()}


def test_a_competing_web_project_update_waits_for_the_held_one_and_is_refused_as_stale(
        http, pg, db, workspace, store, sign_in, monkeypatch):
    mia = sign_in(workspace, "mia")
    made = saved(http.post("/v1/web-projects", headers=mia, json=project_body(workspace, visibility="private")))
    url = f"/v1/web-projects/{made['id']}"

    def update(title):
        return lambda: http.put(url, headers=mia, json=project_body(
            workspace, title=title, expected_revision=made["revision"]))

    a, b, b_blocked, b_done, held = a_held_then_b(monkeypatch, store, pg, update("From A"), update("From B"))
    # B waits on A's row lock while A's save is held, then reads A's commit: its revision is stale.
    assert (b_blocked, b_done) == (True, False)
    assert saved(a)["filename"] == "From A.webproject.zip"
    assert (b.status_code, b.json()["detail"]) == (409, "The project changed. Refresh it before uploading an update.")
    assert held.calls["save"] == 1
    record = _committed(pg, made["id"])
    assert record.filename == "From A.webproject.zip" and _stored_keys(store) == {record.storage_key}
    assert [p["filename"] for _, _, _, p in file_events(db, workspace)] == [
        "Dashboard.webproject.zip", "From A.webproject.zip"]


def test_a_competing_live_preview_update_waits_for_the_held_one_then_wins_with_its_title(
        http, pg, db, workspace, store, sign_in, monkeypatch):
    mia = sign_in(workspace, "mia")
    made = saved(http.post("/v1/live-previews", headers=mia, json={
        "network": workspace["id"], "url": URL, "visibility": "private", "title": "Signup"}))
    url = f"/v1/live-previews/{made['id']}"
    from_a, from_b = "https://a.example.test/", "https://b.example.test/"

    a, b, b_blocked, b_done, held = a_held_then_b(
        monkeypatch, store, pg,
        lambda: http.put(url, headers=mia, json={"network": workspace["id"], "url": from_a, "title": "From A"}),
        lambda: http.put(url, headers=mia, json={"network": workspace["id"], "url": from_b}))
    # B waits on A's row lock, then reads the record and the preview A committed: no title of its
    # own, it keeps A's, read after the lock.
    assert (b_blocked, b_done) == (True, False)
    assert saved(a) == {"id": made["id"], "title": "From A", "url": from_a, "closed_browser_tabs": []}
    assert saved(b) == {"id": made["id"], "title": "From A", "url": from_b, "closed_browser_tabs": []}
    assert held.calls == {"save": 2, "read": 1}
    record = _committed(pg, made["id"])
    assert record.filename == "From A.livepreview.json" and _stored_keys(store) == {record.storage_key}
    assert store.read(record.storage_key) == b'{"url": "https://b.example.test/", "title": "From A"}'
    assert [p["filename"] for _, _, _, p in file_events(db, workspace)] == [
        "Signup.livepreview.json", "From A.livepreview.json", "From A.livepreview.json"]


def test_a_competing_web_project_create_does_not_wait_and_both_of_one_title_are_made(
        http, pg, db, workspace, store, sign_in, monkeypatch):
    mia = sign_in(workspace, "mia")

    def create():
        return http.post("/v1/web-projects", headers=mia, json=project_body(workspace, visibility="private"))

    a, b, b_blocked, b_done, held = a_held_then_b(monkeypatch, store, pg, create, create)
    # A create locks nothing: B is made while A's save is still held.
    assert (b_blocked, b_done) == (False, True)
    a, b = saved(a), saved(b)
    assert a["id"] != b["id"] and a["filename"] == b["filename"] == "Dashboard.webproject.zip"
    with Session(pg) as other:
        names = other.scalars(select(FileRecord.filename).where(FileRecord.workspace_id == workspace["id"])).all()
    assert names == ["Dashboard.webproject.zip", "Dashboard.webproject.zip"]
    assert held.calls["save"] == 2 and len(_stored_keys(store)) == 2


def test_a_titleless_live_preview_update_holds_its_lock_while_it_reads_its_stored_title(
        http, pg, db, workspace, store, sign_in, monkeypatch):
    mia = sign_in(workspace, "mia")
    made = saved(http.post("/v1/live-previews", headers=mia, json={
        "network": workspace["id"], "url": URL, "visibility": "private", "title": "Signup"}))
    url = f"/v1/live-previews/{made['id']}"
    from_a, from_b = "https://a.example.test/", "https://b.example.test/"

    a, b, b_blocked, b_done, held = a_held_then_b(
        monkeypatch, store, pg,
        lambda: http.put(url, headers=mia, json={"network": workspace["id"], "url": from_a}),
        lambda: http.put(url, headers=mia, json={"network": workspace["id"], "url": from_b, "title": "From B"}),
        method="read")
    # A holds the row lock while it reads its stored title: B waits on that lock during the read.
    assert (b_blocked, b_done) == (True, False)
    assert saved(a) == {"id": made["id"], "title": "Signup", "url": from_a, "closed_browser_tabs": []}
    assert saved(b) == {"id": made["id"], "title": "From B", "url": from_b, "closed_browser_tabs": []}
    record = _committed(pg, made["id"])
    assert record.filename == "From B.livepreview.json" and _stored_keys(store) == {record.storage_key}
    assert [p["filename"] for _, _, _, p in file_events(db, workspace)] == [
        "Signup.livepreview.json", "Signup.livepreview.json", "From B.livepreview.json"]
