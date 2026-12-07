"""Recipient order for work dispatched from signed Issue comments."""

from unittest.mock import AsyncMock

import pytest

from app.models import Channel, ChannelMember, EventRecord, IssueThread, WorkspaceMember
from app.services import cloud_agent
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.test_issue_characterization import comment, create, url
from tests.test_visibility import no_push  # noqa: F401


REVERSE_ORDER = "@agent-beta @agent-alpha please review"


@pytest.mark.parametrize(("kind", "content", "targets"), [
    pytest.param("kickoff", REVERSE_ORDER, ["agent-alpha", "agent-beta"], id="kickoff-order"),
    pytest.param("reply", REVERSE_ORDER, ["agent-beta", "agent-alpha"], id="reply-order"),
    pytest.param("continuation", REVERSE_ORDER, ["agent-beta", "agent-alpha"], id="continuation-order"),
    pytest.param("reply", "@agent-alpha explain ``@agent-beta``", ["agent-alpha"], id="reply-double-backticks"),
    pytest.param("continuation", "@agent-alpha explain ``@agent-beta``", ["agent-alpha"], id="continuation-double-backticks"),
    pytest.param("reply", "@agent-alpha explain @agent-be`x`ta", ["agent-alpha"], id="reply-separated-fragments"),
    pytest.param("continuation", "@agent-alpha explain @agent-be`x`ta", ["agent-alpha"], id="continuation-separated-fragments"),
    pytest.param("continuation", "> @agent-beta old request\n\n@agent-alpha @agent-beta please review",
                 ["agent-beta", "agent-alpha"], id="order-includes-quoted-mention"),
])
def test_issue_dispatch_recipient_order(client, db, workspace, sign_in, monkeypatch, kind, content, targets):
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
            newer = Channel(workspace_id=workspace["id"], name="newer-issue-room", status="active",
                            visibility="public", last_event_at=10**13)
            db.add(newer)
            db.flush()
            db.add_all([
                IssueThread(issue_id=iid, channel_id=newer.id),
                ChannelMember(channel_id=newer.id, agent_name="agent-alpha"),
                ChannelMember(channel_id=newer.id, agent_name="agent-beta"),
                EventRecord(
                    id="issue-order-answer", network_id=workspace["id"], type="workspace.message.posted",
                    source="openagents:agent-alpha", target=f"channel/{room}", timestamp=100,
                    payload={"content": "The work is ready", "message_type": "chat"},
                ),
            ])
            db.commit()
            reply["reply_to_event_id"] = "issue-order-answer"

    data = saved(comment(client, workspace, iid, member, content, **reply))
    if kind != "kickoff":
        assert data["channel_name"] == room
    post = db.get(EventRecord, wake.await_args.args[1]["id"])
    assert post.source == "human:reviewer@issue.test"
    if kind == "kickoff":
        assert post.payload["content"].startswith(f"@agent-alpha @agent-beta\n\nRequested work: {content}\n\n")
    else:
        assert post.payload["content"] == content
    assert post.metadata_["target_agents"] == targets
