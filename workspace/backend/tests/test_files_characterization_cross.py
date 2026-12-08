"""Characterizations where Files meets another module (#139 track B, push 1).

Issues publishes a private file it attaches; web projects and live previews
store their content as a file; a room's folder follows its title; generated
images, tasks, skill registration and guest share pages read or write Files
records past its rules (map-files.md §1.8, §3). The assistant-note upload is
pinned in tests/test_assistant_notes.py, skill forks in
test_files_characterization_skills.py.
"""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.models import Channel, CloudAgentConfig, FileRecord, Issue, KanbanTask
from app.services import cloud_agent
from app.services.access_model import create_grant
from app.services.chat_files import day
from tests.characterization_helpers import (  # noqa: F401
    join_share_guest, machine, published_share, saved, share_token, sign_in,
)
from tests.files_helpers import (  # noqa: F401
    add_file, at_each_write, event_types, file_events, observed, outside_world, refuse_writes, row, store,
)
from tests.test_web_projects import body as project_body

pytestmark = pytest.mark.smoke


@pytest.fixture
def http(integration_app):
    with_errors = TestClient(integration_app, raise_server_exceptions=False)
    try:
        yield with_errors
    finally:
        with_errors.close()


def _read_grant(db, ws, fid, email):
    create_grant(db, ws["id"], resource_kind="file", resource_id=fid, grantee_kind="human",
                 grantee_id=email, rights=["read"], granted_by="mia@issue.test")
    db.commit()


def _issues(db, ws):
    db.expire_all()
    return db.scalars(select(Issue).where(Issue.workspace_id == ws["id"])).all()


def test_an_issue_publishes_the_private_file_it_attaches_in_its_own_commit(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    ben = sign_in(workspace, "ben")
    url = f"/v1/issues?network={workspace['id']}"
    mine = add_file(db, workspace, store, "spec.md", "human:mia@issue.test", "private")
    unseen = client.post(url, headers=ben, json={"title": "Unseen", "file_ids": [mine]})
    assert (unseen.status_code, unseen.json()["detail"]) == (404, "Selected file is unavailable")
    _read_grant(db, workspace, mine, "ben@issue.test")
    read_only = client.post(url, headers=ben, json={"title": "Read only", "file_ids": [mine]})
    assert (read_only.status_code, read_only.json()["detail"]) == (
        403, "You cannot share this attachment with the issue")
    assert row(db, mine).visibility == "private" and _issues(db, workspace) == []
    issue = saved(client.post(url, headers=mia, json={"title": "Spec review", "file_ids": [mine]}))
    assert [i.id for i in _issues(db, workspace)] == [issue["id"]]
    assert row(db, mine).visibility == "public"
    # Publishing through an issue records no file event.
    assert event_types(db, workspace) == []


def test_a_web_project_update_stores_the_new_bundle_then_drops_the_old_one(http, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ben = sign_in(workspace, "ben") | machine(workspace)
    made = saved(http.post("/v1/web-projects", headers=mia, json=project_body(workspace, visibility="private")))
    record = row(db, made["id"])
    first_key = record.storage_key
    assert (record.owner, record.visibility, record.filename) == (
        "human:mia@issue.test", "private", "Dashboard.webproject.zip")
    _read_grant(db, workspace, made["id"], "ben@issue.test")
    update = project_body(workspace, title="Next", expected_revision=made["revision"])
    refused = http.put(f"/v1/web-projects/{made['id']}", headers=ben, json=update)
    assert (refused.status_code, refused.json()["detail"]) == (403, "You cannot update this project.")
    refuse_writes(db, "files", "UPDATE")
    failed = http.put(f"/v1/web-projects/{made['id']}", headers=mia, json=update)
    assert failed.status_code == 500
    assert row(db, made["id"]).storage_key == first_key
    keys = {p.relative_to(store.base_dir).as_posix() for p in store.base_dir.rglob("*") if p.is_file()}
    assert keys == {first_key}
    db.execute(text("DROP TRIGGER refused_files_update"))
    db.commit()
    updated = saved(http.put(f"/v1/web-projects/{made['id']}", headers=mia, json=update))
    record = row(db, made["id"])
    assert updated["id"] == made["id"] and record.filename == "Next.webproject.zip"
    with pytest.raises(FileNotFoundError):
        store.read(first_key)
    assert event_types(db, workspace) == ["workspace.file.uploaded", "workspace.file.uploaded"]
    assert db.scalars(select(FileRecord)).all() == [record]


def test_an_issue_whose_insert_fails_leaves_the_file_as_it_was(http, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    mine = add_file(db, workspace, store, "spec.md", "human:mia@issue.test", "private")
    refuse_writes(db, "issues", "INSERT")
    failed = http.post(f"/v1/issues?network={workspace['id']}", headers=mia,
                       json={"title": "Spec review", "file_ids": [mine]})
    assert failed.status_code == 500
    # Read from another connection: what the failed request committed.
    assert observed(FileRecord, mine).visibility == "private"
    assert _issues(db, workspace) == []


def test_a_live_preview_is_read_with_the_signed_in_persons_rights(client, db, workspace, store, sign_in):
    from tests.test_live_previews import URL

    mia = sign_in(workspace, "mia") | machine(workspace)
    ben = sign_in(workspace, "ben") | machine(workspace)
    made = saved(client.post("/v1/live-previews", headers=mia,
                             json={"network": workspace["id"], "url": URL, "visibility": "private"}))
    record = row(db, made["id"])
    assert (record.owner, record.visibility) == ("human:mia@issue.test", "private")
    info = f"/v1/live-previews/{made['id']}?network={workspace['id']}"
    assert saved(client.get(info, headers=mia))["url"] == URL
    assert client.get(info, headers=ben).status_code == 404
    assert client.put(f"/v1/live-previews/{made['id']}", headers=ben,
                      json={"network": workspace["id"], "url": URL}).status_code == 404
    assert event_types(db, workspace) == ["workspace.file.uploaded"]


# ---------------------------------------------------------------------------
# A room's folder follows its title, in the room's own commit
# ---------------------------------------------------------------------------

def _room_file(http, db, workspace, sign_in):
    db.add(Channel(workspace_id=workspace["id"], name="r1", title="ห้องใหม่", visibility="public", status="active"))
    db.commit()
    mia = sign_in(workspace, "mia") | machine(workspace)
    made = saved(http.post("/v1/files", headers=mia, data={"network": workspace["id"], "channel_name": "r1"},
                           files={"file": ("a.txt", b"x", "text/plain")}))
    assert made["filename"] == f"chat/ห้องใหม่/{day()}/a.txt"
    return made["id"], f"/v1/workspaces/{workspace['id']}/channels/r1"


def _title(workspace):
    """The room's title as another connection sees it."""
    from app.database import SessionLocal

    with SessionLocal() as other:
        return other.scalars(select(Channel.title).where(Channel.workspace_id == workspace["id"],
                                                         Channel.name == "r1")).one()


@pytest.mark.smoke
def test_a_room_rename_moves_its_folder_in_the_same_commit(http, db, workspace, store, sign_in):
    """Room's folder bridge and the room rename commit together."""
    fid, url = _room_file(http, db, workspace, sign_in)

    def committed(table):
        return table, _title(workspace), observed(FileRecord, fid).filename

    with at_each_write({"channels", "files"}, committed) as seen:
        renamed = http.patch(url, headers=machine(workspace), json={"title": "งาน/ลูกค้า"})
    assert renamed.status_code == 200, renamed.text
    # At each write of the room and of its file, neither change is committed yet.
    before = ("ห้องใหม่", f"chat/ห้องใหม่/{day()}/a.txt")
    assert sorted({table for table, *_ in seen}) == ["channels", "files"]
    assert {tuple(state) for _, *state in seen} == {before}
    assert (_title(workspace), observed(FileRecord, fid).filename) == (
        "งาน/ลูกค้า", f"chat/งาน-ลูกค้า/{day()}/a.txt")


def test_a_folder_that_cannot_follow_its_room_fails_the_rename(http, db, workspace, store, sign_in):
    fid, url = _room_file(http, db, workspace, sign_in)
    refuse_writes(db, "files", "UPDATE")
    failed = http.patch(url, headers=machine(workspace), json={"title": "Later"})
    assert failed.status_code == 500
    assert (_title(workspace), observed(FileRecord, fid).filename) == ("ห้องใหม่", f"chat/ห้องใหม่/{day()}/a.txt")


# ---------------------------------------------------------------------------
# Other modules that write or read Files records past its rules (map-files.md §3)
# ---------------------------------------------------------------------------

def test_a_generated_image_is_saved_for_its_room_with_no_file_event(db, workspace, store, monkeypatch):
    room = workspace["channel"]["name"]
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="artist", provider="openai",
                            model="gpt-image-1", category="image", api_key="test-key"))
    db.commit()

    async def draw(**kwargs):
        return b"\x89PNGcat", "png"

    monkeypatch.setattr(cloud_agent, "image_generation", draw)
    cloud_agent._run_cloud_invocation(workspace["id"], {
        "id": f"ask-{time.time_ns()}", "type": "workspace.message.posted", "source": "human:mia@issue.test",
        "target": f"channel/{room}", "timestamp": int(time.time() * 1000), "visibility": "channel",
        "payload": {"content": "@artist draw a cat"}, "metadata": {"target_agents": ["artist"]}})
    (image,) = db.scalars(select(FileRecord)).all()
    assert (image.owner, image.uploaded_by, image.channel_name, image.visibility, image.content_type) == (
        "openagents:artist", "openagents:artist", room, None, "image/png")
    assert store.read(image.storage_key) == b"\x89PNGcat"
    assert event_types(db, workspace) == []


def test_a_task_keeps_a_private_file_its_maker_cannot_read(client, db, workspace, store, sign_in):
    ben = sign_in(workspace, "ben") | machine(workspace)
    theirs = add_file(db, workspace, store, "theirs.md", "human:mia@issue.test", "private")
    trashed = add_file(db, workspace, store, "old.md", "human:ben@issue.test", "public", status="deleted")
    task = saved(client.post("/v1/tasks", headers=ben, json={
        "network": workspace["id"], "title": "Read it", "file_ids": [theirs, trashed, "no-such-file"]}))
    assert task["file_ids"] == [theirs]
    assert db.get(KanbanTask, task["id"]).file_ids == [theirs]


def test_a_skill_registers_from_a_private_file_its_registrar_cannot_read(client, db, workspace, store, sign_in):
    from tests.test_skill_registry import VALID_SKILL

    ben = sign_in(workspace, "ben") | machine(workspace)
    theirs = add_file(db, workspace, store, "notes.md", "human:mia@issue.test", "private", data=VALID_SKILL)
    assert client.get(f"/v1/files/{theirs}", headers=ben).status_code == 403
    registered = saved(client.post(f"/v1/workspaces/{workspace['id']}/skills/custom", headers=ben, json={
        "file_id": theirs, "id": "release-notes-helper", "name": "Release Notes Helper",
        "description": "Draft release notes.", "filename": "notes.md"}))
    assert registered["file_id"] == theirs
    trashed = add_file(db, workspace, store, "gone.md", "human:ben@issue.test", "public", data=VALID_SKILL,
                       status="deleted")
    gone = client.post(f"/v1/workspaces/{workspace['id']}/skills/custom", headers=ben, json={
        "file_id": trashed, "id": "gone-helper", "filename": "gone.md"})
    assert (gone.status_code, gone.json()["message"]) == (404, "File not found")


def test_a_share_page_guest_opens_the_rooms_private_files(client, db, store):
    jam = published_share(client)
    ws, room = {"id": jam["workspaceId"]}, jam["channel"]["name"]
    token = share_token(jam)
    join_share_guest(client, token)
    in_room = add_file(db, ws, store, "plan.md", "human:owner@issue.test", "private", channel_name=room,
                       data=b"room plan")
    attached = add_file(db, ws, store, "brief.md", "human:owner@issue.test", "private", data=b"brief")
    elsewhere = add_file(db, ws, store, "secret.md", "human:owner@issue.test", "private", data=b"secret")
    from app.models import EventRecord
    db.add(EventRecord(id=f"att-{time.time_ns()}", network_id=ws["id"], type="workspace.message.posted",
                       source="human:owner@issue.test", target=f"channel/{room}", timestamp=int(time.time() * 1000),
                       payload={"content": "see", "attachments": [{"fileId": attached}]}, metadata_={}))
    db.commit()
    listed = saved(client.get(f"/v1/guest-links/public/{token}/resources"))
    assert [f["id"] for f in listed["files"]] == [in_room]
    for fid, data in ((in_room, b"room plan"), (attached, b"brief")):
        opened = client.get(f"/v1/guest-links/public/{token}/files/{fid}")
        assert (opened.status_code, opened.content) == (200, data)
    assert client.get(f"/v1/guest-links/public/{token}/files/{elsewhere}").status_code == 404
