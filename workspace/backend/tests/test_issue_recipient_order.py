"""Recipient order for work dispatched from signed Issue comments."""

from unittest.mock import AsyncMock

import pytest

from app.models import Channel, ChannelMember, CloudAgentConfig, EventRecord, IssueThread, WorkflowRun, WorkspaceMember
from app.services import cloud_agent
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.test_issue_characterization import comment, create, make_agent_private, url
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
    pytest.param("reply", "Please ask @agent-alpha and @agent-beta+ops", ["agent-alpha"], id="reply-room-matcher"),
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


@pytest.mark.parametrize("explicit_reply", [True, False], ids=["reply", "continuation"])
def test_issue_post_keeps_active_workflow_human_step(client, db, workspace, sign_in, monkeypatch, explicit_reply):
    member = sign_in(workspace, "reviewer")
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "reviewer@issue.test"
    room = Channel(workspace_id=workspace["id"], name="issue-workflow", status="active", visibility="public",
                   orchestration_mode="workflow", workflow_id="issue-template")
    db.add(room)
    db.flush()
    db.add_all([
        ChannelMember(channel_id=room.id, agent_name="agent-alpha"),
        WorkflowRun(workspace_id=workspace["id"], channel_name=room.name, workflow_id=room.workflow_id,
                    snapshot={"steps": [{"id": "review", "assignee": {"kind": "human", "human": "reviewer@issue.test"}}]},
                    current_step="review", status="running"),
    ])
    reply = {}
    if explicit_reply:
        db.add(EventRecord(
            id="workflow-prior-answer", network_id=workspace["id"], type="workspace.message.posted",
            source="openagents:agent-alpha", target=f"channel/{room.name}", timestamp=100,
            payload={"content": "The review is ready", "message_type": "chat"},
        ))
        reply["reply_to_event_id"] = "workflow-prior-answer"
    db.commit()
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    iid = create(client, workspace, member)["id"]
    saved(client.post(url(workspace, f"/{iid}/links"), headers=member, json={"channel_name": room.name}))

    data = saved(comment(client, workspace, iid, member, "@agent-alpha please review", **reply))
    assert data["channel_name"] == room.name
    post = db.get(EventRecord, wake.await_args.args[1]["id"])
    assert post.metadata_["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize("explicit_reply", [True, False], ids=["reply", "continuation"])
@pytest.mark.parametrize(("content", "targets"), [
    pytest.param("@agent-alpha please review", ["__no_response__"], id="other-agent"),
    pytest.param("> @agent-beta old request\n\n@agent-alpha please review", ["agent-beta"], id="quoted-step-agent"),
    pytest.param("@agent-alpha explain `@bots`", ["agent-beta"], id="workflow-group-reading"),
])
def test_passive_issue_workflow_reads_for_its_step(client, db, workspace, sign_in, monkeypatch,
                                                   explicit_reply, content, targets):
    member = sign_in(workspace, "reviewer")
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "reviewer@issue.test"
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="reviewer@issue.test", status="online"))
    room = Channel(workspace_id=workspace["id"], name="passive-issue-workflow", status="active", visibility="public",
                   response_mode="passive", orchestration_mode="workflow", workflow_id="issue-template")
    db.add(room)
    db.flush()
    db.add_all([
        ChannelMember(channel_id=room.id, agent_name="agent-alpha"),
        ChannelMember(channel_id=room.id, agent_name="agent-beta"),
        WorkflowRun(workspace_id=workspace["id"], channel_name=room.name, workflow_id=room.workflow_id,
                    snapshot={"steps": [{"id": "work", "assignee": {"kind": "agent", "agent": "agent-beta"}}]},
                    current_step="work", status="running"),
    ])
    reply = {}
    if explicit_reply:
        db.add(EventRecord(
            id="bot-workflow-prior-answer", network_id=workspace["id"], type="workspace.message.posted",
            source="openagents:agent-beta", target=f"channel/{room.name}", timestamp=100,
            payload={"content": "Earlier workflow result", "message_type": "chat"},
        ))
        reply["reply_to_event_id"] = "bot-workflow-prior-answer"
    db.commit()
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    iid = create(client, workspace, member)["id"]
    saved(client.post(url(workspace, f"/{iid}/links"), headers=member, json={"channel_name": room.name}))
    data = saved(comment(client, workspace, iid, member, content, **reply))
    assert data["channel_name"] == room.name
    post = db.get(EventRecord, wake.await_args.args[1]["id"])
    assert post.metadata_["target_agents"] == targets


def test_issue_post_keeps_the_room_director_gate(client, db, workspace, sign_in, monkeypatch):
    sign_in(workspace, "owner")
    member = sign_in(workspace, "reviewer")
    make_agent_private(db, workspace)
    room = Channel(workspace_id=workspace["id"], name="directed-issue-room", status="active", visibility="public",
                   director_email="owner@issue.test", response_mode="passive")
    db.add(room)
    db.flush()
    db.add(ChannelMember(channel_id=room.id, agent_name="agent-alpha"))
    db.commit()
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    iid = create(client, workspace, member)["id"]
    saved(client.post(url(workspace, f"/{iid}/links"), headers=member, json={"channel_name": room.name}))

    data = saved(comment(client, workspace, iid, machine(workspace), "@agent-alpha please review",
                         source="human:reviewer@issue.test"))
    assert data["channel_name"] == room.name
    post = db.get(EventRecord, wake.await_args.args[1]["id"])
    assert post.metadata_["blocked_agents"] == ["agent-alpha"]
    assert post.metadata_["informational"] is True
    assert post.metadata_["target_agents"] == ["__no_response__"]


def test_issue_post_keeps_the_personal_room_gate(client, db, workspace, sign_in, monkeypatch):
    owner = sign_in(workspace, "owner")
    room = Channel(workspace_id=workspace["id"], name="personal-issue-room", status="active", visibility="private",
                   owner_email="owner@issue.test")
    db.add_all([
        room,
        WorkspaceMember(workspace_id=workspace["id"], agent_name="yumi", agent_type="cloud:openagents"),
        CloudAgentConfig(workspace_id=workspace["id"], agent_name="yumi", provider="openagents",
                         model="test", api_key="test"),
    ])
    db.flush()
    db.add(ChannelMember(channel_id=room.id, agent_name="yumi"))
    db.commit()
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    iid = create(client, workspace, owner)["id"]
    headers = machine(workspace)
    saved(client.post(url(workspace, f"/{iid}/links"), headers=headers, json={"channel_name": room.name}))

    data = saved(comment(client, workspace, iid, headers, "@yumi please review", source="human:owner@issue.test"))
    assert data["channel_name"] == room.name
    post = db.get(EventRecord, wake.await_args.args[1]["id"])
    assert post.metadata_["target_agents"] == ["yumi"]
