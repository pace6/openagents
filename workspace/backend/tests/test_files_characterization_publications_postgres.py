"""PostgreSQL characterizations of the requests that compete with a publication while its
storage save waits (#139 track B, push 4).

A web project or live preview update locks its record (SELECT ... FOR UPDATE) before it stores
the new content, and holds the lock until its commit. Request A's save is held in the store;
request B is sent from another thread while it is held. These pins read what was committed from
another connection, and pin what 83434bd9 does:

- a competing update waits for A's commit, then reads the record A committed: a web project's
  stale revision is refused, a live preview's update wins and keeps A's title;
- a competing create takes no lock and does not wait: two projects of one title are both made.
"""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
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


class HeldSave:
    """The Workspace's file store, whose first save (request A's) waits until the test releases it."""

    def __init__(self, store):
        self.store = store
        self.saves = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.store, name)

    def save(self, *args, **kwargs):
        with self._lock:
            self.saves += 1
            first = self.saves == 1
        if first:
            self.entered.set()
            if not self.release.wait(20):
                raise RuntimeError("the held save was never released")
        return self.store.save(*args, **kwargs)


def _sent(call):
    """`call` running on its own thread: (the thread, a dict that gets its "response")."""
    out = {}
    thread = threading.Thread(target=lambda: out.update(response=call()), daemon=True)
    thread.start()
    return thread, out


def a_held_then_b(monkeypatch, store, first, second, wait=1.5):
    """A is sent and held in its save; then B is sent. Returns (A's reply, B's reply, whether B
    was still waiting `wait` seconds later, while A's save was still held, and the held store)."""
    held = HeldSave(store)
    monkeypatch.setattr(storage, "_store", held)
    a_thread, a = _sent(first)
    assert held.entered.wait(10), "A never reached its save"
    b_thread, b = _sent(second)
    b_thread.join(wait)
    b_waited = b_thread.is_alive()
    held.release.set()
    a_thread.join(20)
    b_thread.join(20)
    assert not a_thread.is_alive() and not b_thread.is_alive()
    return a["response"], b["response"], b_waited, held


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

    a, b, b_waited, held = a_held_then_b(monkeypatch, store, update("From A"), update("From B"))
    # B waits on A's row lock while A's save is held, then reads A's commit: its revision is stale.
    assert b_waited is True
    assert saved(a)["filename"] == "From A.webproject.zip"
    assert (b.status_code, b.json()["detail"]) == (409, "The project changed. Refresh it before uploading an update.")
    assert held.saves == 1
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

    a, b, b_waited, held = a_held_then_b(
        monkeypatch, store,
        lambda: http.put(url, headers=mia, json={"network": workspace["id"], "url": from_a, "title": "From A"}),
        lambda: http.put(url, headers=mia, json={"network": workspace["id"], "url": from_b}))
    # B waits on A's row lock, then reads the record and the preview A committed: no title of its
    # own, it keeps A's.
    assert b_waited is True
    assert saved(a) == {"id": made["id"], "title": "From A", "url": from_a, "closed_browser_tabs": []}
    assert saved(b) == {"id": made["id"], "title": "From A", "url": from_b, "closed_browser_tabs": []}
    assert held.saves == 2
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

    a, b, b_waited, held = a_held_then_b(monkeypatch, store, create, create, wait=10)
    # A create locks nothing: B is made while A's save is still held.
    assert b_waited is False
    a, b = saved(a), saved(b)
    assert a["id"] != b["id"] and a["filename"] == b["filename"] == "Dashboard.webproject.zip"
    with Session(pg) as other:
        names = other.scalars(select(FileRecord.filename).where(FileRecord.workspace_id == workspace["id"])).all()
    assert names == ["Dashboard.webproject.zip", "Dashboard.webproject.zip"]
    assert held.saves == 2 and len(_stored_keys(store)) == 2
