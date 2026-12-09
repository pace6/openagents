"""Characterizations where Files meets another module (#139 track B, push 1).

Issues publishes a private file it attaches; web projects and live previews
store their content as a file; tasks, skill registration and guest share pages
read or write Files records past its rules (map-files.md §1.8, §3). The
assistant-note upload is pinned in tests/test_assistant_notes.py, skill forks in
test_files_characterization_skills.py.
"""

import asyncio
import time

import pytest

from app.models import KanbanTask
from tests.characterization_helpers import (  # noqa: F401
    join_share_guest, machine, published_share, saved, share_token, sign_in,
)
from tests.files_helpers import (  # noqa: F401
    add_file, file_events, outside_world, row, store,
)

pytestmark = pytest.mark.smoke


# ---------------------------------------------------------------------------
# Other modules that write or read Files records past its rules (map-files.md §3)
# ---------------------------------------------------------------------------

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
