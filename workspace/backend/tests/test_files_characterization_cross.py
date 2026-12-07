"""Characterizations where Files meets another module (#139 track B, push 1).

Issues publishes a private file it attaches; web projects store and replace
their bundle as a file. The room folder that follows a room's title is pinned
in tests/test_chat_files.py, and the assistant-note upload in
tests/test_assistant_notes.py.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.models import FileRecord, Issue
from app.services.access_model import create_grant
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.files_helpers import add_file, event_types, refuse_writes, row, store  # noqa: F401
from tests.test_visibility import no_push  # noqa: F401
from tests.test_web_projects import body as project_body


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
