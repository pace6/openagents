"""Recipient order for work dispatched from signed Issue comments."""

from unittest.mock import AsyncMock

import pytest

from app.models import EventRecord, WorkspaceMember
from app.services import cloud_agent
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.test_issue_characterization import comment, create, url
from tests.test_visibility import no_push  # noqa: F401


@pytest.mark.parametrize(("kind", "targets"), [
    ("kickoff", ["agent-alpha", "agent-beta"]),
    ("reply", ["agent-beta", "agent-alpha"]),
    ("continuation", ["agent-beta", "agent-alpha"]),
])
def test_issue_dispatch_recipient_order(client, db, workspace, sign_in, monkeypatch, kind, targets):
    member = sign_in(workspace, "reviewer")
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "reviewer@issue.test"
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="reviewer@issue.test", status="online"))
    db.commit()
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    issue = create(client, workspace, member)
    iid = issue["id"]
    saved(client.post(url(workspace, f"/{iid}/participants"), headers=member, json={
        "participants": [{"kind": "agent", "id": name} for name in ("agent-alpha", "agent-beta")],
    }))

    reply = {}
    if kind != "kickoff":
        room = saved(comment(client, workspace, iid, member, "@agent-alpha @agent-beta start"))["channel_name"]
        if kind == "reply":
            db.add(EventRecord(
                id="issue-order-answer", network_id=workspace["id"], type="workspace.message.posted",
                source="openagents:agent-alpha", target=f"channel/{room}", timestamp=100,
                payload={"content": "The work is ready", "message_type": "chat"},
            ))
            db.commit()
            reply["reply_to_event_id"] = "issue-order-answer"

    content = "@agent-beta @agent-alpha please review"
    data = saved(comment(client, workspace, iid, member, content, **reply))
    if kind != "kickoff":
        assert data["channel_name"] == room
    post = db.get(EventRecord, wake.await_args.args[1]["id"])
    assert post.source == "human:reviewer@issue.test"
    assert content in post.payload["content"]
    assert post.metadata_["target_agents"] == targets
