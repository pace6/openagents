"""A skill fork writes a Files record past Files' rules (#139 track B, push 1; map-files.md §3).

The publisher and the fork's recipient sign in with signed Workspace sessions,
which the registry verifies as it verifies any identity.
"""

import pytest
from sqlalchemy import select

from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import FileRecord
from tests.files_helpers import event_types, outside_world, store  # noqa: F401
from tests.test_skill_registry import _headers, _publish, _upload_and_register

pytestmark = pytest.mark.smoke


@pytest.fixture
def signed(monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "issue-wire-test-secret-at-least-32-bytes")

    def signed(email, name):
        token, _ = mint_workspace_session({"email": email, "display_name": name, "email_verified": True})
        return token

    return signed


def test_a_skill_fork_writes_a_public_record_with_no_file_event(client, db, workspace, store, signed):
    publisher = signed("test@example.com", "Test Publisher")
    recipient = signed("target@example.com", "Target User")
    published = _publish(client, workspace, _upload_and_register(client, workspace), bearer=publisher)
    made = client.post("/v1/workspaces", json={"name": "Fork Target", "agent_name": "target-agent",
                                               "creator_email": "target@example.com"}).json()["data"]
    target = {"id": made["workspaceId"], "token": made["token"]}
    forked = client.post(f"/v1/registry/skills/{published['id']}/fork",
                         json={"workspace_id": target["id"], "version_id": published["latestVersion"]["id"]},
                         headers=_headers(target, recipient))
    assert forked.status_code == 200, forked.text
    db.expire_all()
    (record,) = db.scalars(select(FileRecord).where(FileRecord.workspace_id == target["id"])).all()
    # No owner and no visibility: a public record of the Workspace.
    assert (record.filename, record.owner, record.visibility, record.uploaded_by) == (
        "skills/release-notes-helper.md", None, None, "human:target@example.com")
    listed = client.get(f"/v1/files?network={target['id']}", headers={"X-Workspace-Token": target["token"]}).json()
    assert [(f["id"], f["effective_visibility"]) for f in listed["data"]["files"]] == [(record.id, "public")]
    assert event_types(db, target) == []
