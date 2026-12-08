"""Recipient order for work dispatched from signed Issue comments."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Channel, ChannelMember, CloudAgentConfig, EventRecord, Issue, IssueComment, IssueThread, WorkflowRun, WorkspaceMember,
)
from app.services import cloud_agent
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.test_issue_characterization import comment, create, make_agent_private, url
from tests.test_visibility import no_push  # noqa: F401


REVERSE_ORDER = "@agent-beta @agent-alpha please review"
LAZY_QUOTE_CODE = "@agent-alpha review\n\n> Example `foo\n@agent-beta`"
QUOTED_MENTION_AND_CODE = "@agent-alpha review\n\n> @agent-beta shared `an example`"


def link_newer_competing_room(db, workspace, issue_id, *agents):
    newer = Channel(workspace_id=workspace["id"], name="newer-issue-room", status="active",
                    visibility="public", last_event_at=10**13)
    db.add(newer)
    db.flush()
    db.add(IssueThread(issue_id=issue_id, channel_id=newer.id))
    db.add_all([ChannelMember(channel_id=newer.id, agent_name=agent) for agent in agents])
    db.commit()


def link_passive_room(client, db, workspace, issue_id, headers, explicit_reply):
    room = Channel(workspace_id=workspace["id"], name="issue-work-existing", status="active", visibility="public",
                   response_mode="passive")
    db.add(room)
    db.flush()
    agents = ("agent-alpha", "agent-beta")
    db.add_all([ChannelMember(channel_id=room.id, agent_name=agent) for agent in agents])
    reply = {}
    if explicit_reply:
        db.add(EventRecord(
            id="prior-issue-work", network_id=workspace["id"], type="workspace.message.posted",
            source="openagents:agent-alpha", target=f"channel/{room.name}", timestamp=100,
            payload={"content": "Earlier work", "message_type": "chat"},
        ))
        reply["reply_to_event_id"] = "prior-issue-work"
    db.commit()
    saved(client.post(url(workspace, f"/{issue_id}/links"), headers=headers, json={"channel_name": room.name}))
    if explicit_reply:
        link_newer_competing_room(db, workspace, issue_id, *agents)
    return room.name, reply


def saved_comment_and_post_ids(db, workspace, issue_id):
    with Session(db.get_bind()) as committed:
        comments = set(committed.scalars(select(IssueComment.id).where(IssueComment.issue_id == issue_id)))
        posts = set(committed.scalars(select(EventRecord.id).where(
            EventRecord.network_id == workspace["id"], EventRecord.type == "workspace.message.posted",
            EventRecord.target.startswith("channel/"),
        )))
    return comments, posts


def newly_committed_room_posts(session, workspace, earlier_ids):
    return session.scalars(select(EventRecord).where(
        EventRecord.network_id == workspace["id"], EventRecord.type == "workspace.message.posted",
        EventRecord.target.startswith("channel/"), EventRecord.id.not_in(earlier_ids),
    )).all()


@pytest.mark.smoke
def test_existing_work_continues_latest_or_referenced_room_without_joining_a_quoted_agent(
    client, db, workspace, sign_in, monkeypatch,
):
    member = sign_in(workspace, "reviewer")
    alpha = db.get(WorkspaceMember, (workspace["id"], "agent-alpha"))
    alpha.owner_email = "reviewer@issue.test"
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="reviewer@issue.test", status="online"))
    db.commit()
    iid = create(client, workspace, member)["id"]
    saved(client.post(url(workspace, f"/{iid}/participants"), headers=member, json={
        "participants": [{"kind": "agent", "id": name} for name in ("agent-alpha", "agent-beta")],
    }))
    rooms = [
        Channel(workspace_id=workspace["id"], name=name, status="active", visibility="public", last_event_at=stamp)
        for name, stamp in (("issue-work-old", 100), ("issue-work-recent", 10**13))
    ]
    db.add_all(rooms)
    db.flush()
    for room in rooms:
        db.add(IssueThread(issue_id=iid, channel_id=room.id))
        db.add(ChannelMember(channel_id=room.id, agent_name="agent-alpha"))
    db.add(EventRecord(id="older-answer", network_id=workspace["id"], type="workspace.message.posted",
                       source="openagents:agent-alpha", target="channel/issue-work-old", timestamp=100,
                       payload={"content": "Earlier work", "message_type": "chat"}))
    db.commit()
    before = set(db.scalars(select(Channel.id).where(Channel.workspace_id == workspace["id"])))
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    for ref, expected in (({}, "issue-work-recent"), ({"reply_to_event_id": "older-answer"}, "issue-work-old")):
        _, earlier = saved_comment_and_post_ids(db, workspace, iid)
        result = saved(comment(client, workspace, iid, member, QUOTED_MENTION_AND_CODE, **ref))
        assert result["channel_name"] == expected
        with Session(db.get_bind()) as reader:
            (post,) = newly_committed_room_posts(reader, workspace, earlier)
            assert (post.target, post.payload["content"], post.metadata_["target_agents"]) == (
                f"channel/{expected}", QUOTED_MENTION_AND_CODE, ["agent-alpha"],
            )
            room_ids = select(IssueThread.channel_id).where(IssueThread.issue_id == iid)
            assert list(reader.scalars(select(ChannelMember.agent_name)
                                       .where(ChannelMember.channel_id.in_(room_ids)))) == ["agent-alpha"] * 2
            assert set(reader.scalars(select(Channel.id).where(Channel.workspace_id == workspace["id"]))) == before


@pytest.mark.parametrize("explicit_reply", [True, False], ids=["reply", "continuation"])
@pytest.mark.parametrize(("content", "targets"), [
    pytest.param("Please ask @agent-alpha+ops\n\n> See`x`@agent-beta", ["__no_response__"], id="suffix-and-quote"),
    pytest.param("Please ask @agent-alpha and @bots", ["agent-alpha", "agent-beta"], id="group-bots"),
    pytest.param("Please ask @agent-alpha and @all", ["agent-alpha", "agent-beta"], id="group-all"),
    pytest.param("@agent-alpha review with @all", ["agent-alpha"], id="leading-before-group"),
    pytest.param("@agent-alpha review with @agent-beta", ["agent-alpha"], id="leading-before-later-bot"),
])
def test_linked_issue_work_uses_room_leading_rule(client, db, workspace, sign_in, monkeypatch,
                                                  explicit_reply, content, targets):
    member = sign_in(workspace, "reviewer")
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "reviewer@issue.test"
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="reviewer@issue.test", status="online"))
    db.commit()
    iid = create(client, workspace, member)["id"]
    room, reply = link_passive_room(client, db, workspace, iid, member, explicit_reply)
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    _, earlier_posts = saved_comment_and_post_ids(db, workspace, iid)

    data = saved(comment(client, workspace, iid, member, content, **reply))
    assert data["channel_name"] == room
    with Session(db.get_bind()) as committed:
        (post,) = newly_committed_room_posts(committed, workspace, earlier_posts)
        assert (post.target, post.payload["content"], post.metadata_["target_agents"]) == (
            f"channel/{room}", content, targets,
        )


@pytest.mark.parametrize("explicit_reply", [True, False], ids=["reply", "continuation"])
@pytest.mark.parametrize("content", [
    pytest.param("Please ask @agent-alpha+ops and @agent-beta", id="allowed-suffixed"),
    pytest.param("Please ask @agent-alpha and @agent-beta+ops", id="denied-suffixed"),
])
def test_issue_work_keeps_access_warning_and_progress(client, db, workspace, sign_in, monkeypatch,
                                                       explicit_reply, content):
    member = sign_in(workspace, "reviewer")
    sign_in(workspace, "owner")
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "reviewer@issue.test"
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="owner@issue.test", status="online"))
    db.commit()
    iid = create(client, workspace, member)["id"]
    room, reply = link_passive_room(client, db, workspace, iid, member, explicit_reply)
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    _, earlier_posts = saved_comment_and_post_ids(db, workspace, iid)

    data = saved(comment(client, workspace, iid, member, content, **reply))
    assert data["channel_name"] == room
    assert data["dispatch_error"] == (
        "Your comment was posted, but agent-beta wasn’t asked to work. "
        "Ask Owner to enable sharing or require approval in this issue’s Details."
    )
    with Session(db.get_bind()) as committed:
        assert committed.get(IssueComment, data["id"]).content == content
        assert committed.get(Issue, iid).status == "in_progress"
        posts = newly_committed_room_posts(committed, workspace, earlier_posts)
        (notice,) = [event for event in posts if event.source == "system:workspace"
                     and event.metadata_.get("system_notice") == "agent_access_required"]
        assert notice.target == f"channel/{room}"
        assert "agent-beta" in notice.payload["content"]
        (post,) = [event for event in posts if event.id != notice.id]
        assert (post.target, post.payload["content"]) == (f"channel/{room}", content)
        assert post.metadata_["blocked_agents"] == ["agent-beta"]
        assert post.metadata_["target_agents"] == ["__no_response__"]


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
    pytest.param("reply", LAZY_QUOTE_CODE, ["agent-alpha"], id="reply-lazy-quote-code"),
    pytest.param("continuation", LAZY_QUOTE_CODE, ["agent-alpha"], id="continuation-lazy-quote-code"),
    pytest.param("reply", QUOTED_MENTION_AND_CODE, ["agent-alpha"], id="reply-quote-marker"),
    pytest.param("continuation", QUOTED_MENTION_AND_CODE, ["agent-alpha"], id="continuation-quote-marker"),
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
            db.add(EventRecord(
                id="issue-order-answer", network_id=workspace["id"], type="workspace.message.posted",
                source="openagents:agent-alpha", target=f"channel/{room}", timestamp=100,
                payload={"content": "The work is ready", "message_type": "chat"},
            ))
            link_newer_competing_room(db, workspace, iid, "agent-alpha", "agent-beta")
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


@pytest.mark.parametrize(("mode", "content", "http_status", "targets"), [
    pytest.param(None, "Please ask @agent-beta+ops", 409, None, id="closed-suffixed-handle"),
    pytest.param(None, "請@agent-beta", 200, None, id="closed-cjk-prefix"),
    pytest.param("proactive", "Please ask @agent-beta+ops", 200, ["agent-beta"], id="proactive-reply-suffix"),
    pytest.param("passive", "Please ask @agent-beta+ops", 200, ["__no_response__"], id="passive-reply-suffix"),
])
def test_issue_comment_preserves_mention_acceptance(client, db, workspace, sign_in, monkeypatch,
                                                    mode, content, http_status, targets):
    member = sign_in(workspace, "reviewer")
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="reviewer@issue.test", status="online"))
    db.commit()
    iid = create(client, workspace, member)["id"]
    saved(client.post(url(workspace, f"/{iid}/participants"), headers=member, json={
        "participants": [{"kind": "agent", "id": "agent-beta"}],
    }))
    reply = {}
    if mode is None:
        saved(client.patch(url(workspace, f"/{iid}"), headers=member, json={"status": "closed"}))
    else:
        room = saved(comment(client, workspace, iid, member, "@agent-beta start"))["channel_name"]
        db.query(Channel).filter_by(workspace_id=workspace["id"], name=room).one().response_mode = mode
        db.add(EventRecord(
            id="issue-acceptance-answer", network_id=workspace["id"], type="workspace.message.posted",
            source="openagents:agent-beta", target=f"channel/{room}", timestamp=100,
            payload={"content": "The work is ready", "message_type": "chat"},
        ))
        link_newer_competing_room(db, workspace, iid, "agent-beta")
        reply["reply_to_event_id"] = "issue-acceptance-answer"

    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    before = saved_comment_and_post_ids(db, workspace, iid) if targets is None else None
    response = comment(client, workspace, iid, member, content, **reply)
    assert response.status_code == http_status, response.text
    if targets is None:
        wake.assert_not_awaited()
        comments, posts = saved_comment_and_post_ids(db, workspace, iid)
        expected_comments = before[0] | {saved(response)["id"]} if http_status == 200 else before[0]
        assert comments == expected_comments
        assert posts == before[1]
        if http_status == 200:
            with Session(db.get_bind()) as committed:
                assert committed.get(IssueComment, saved(response)["id"]).content == content
    else:
        assert saved(response)["channel_name"] == room
        post = db.get(EventRecord, wake.await_args.args[1]["id"])
        assert post.payload["content"] == content
        assert post.metadata_["target_agents"] == targets


@pytest.mark.parametrize(("content", "targets"), [
    pytest.param("Please ask @agent-beta+ops", ["agent-beta"], id="suffix"),
    pytest.param("請@agent-beta", None, id="cjk"),
])
def test_issue_mention_routes_fresh_work(client, db, workspace, sign_in, monkeypatch, content, targets):
    member = sign_in(workspace, "reviewer")
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="reviewer@issue.test", status="online"))
    db.commit()
    iid = create(client, workspace, member)["id"]
    saved(client.post(url(workspace, f"/{iid}/participants"), headers=member, json={
        "participants": [{"kind": "agent", "id": "agent-beta"}],
    }))
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    before = saved_comment_and_post_ids(db, workspace, iid) if targets is None else None
    response = saved(comment(client, workspace, iid, member, content))
    if targets:
        assert response.get("channel_name"), response
        post = db.get(EventRecord, wake.await_args.args[1]["id"])
        assert post.metadata_["target_agents"] == targets
    else:
        assert not response.get("channel_name")
        wake.assert_not_awaited()
        comments, posts = saved_comment_and_post_ids(db, workspace, iid)
        assert comments == before[0] | {response["id"]}
        assert posts == before[1]
        with Session(db.get_bind()) as committed:
            assert committed.get(IssueComment, response["id"]).content == content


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
    if explicit_reply:
        link_newer_competing_room(db, workspace, iid, "agent-alpha")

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
    if explicit_reply:
        link_newer_competing_room(db, workspace, iid, "agent-alpha", "agent-beta")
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
