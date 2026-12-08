"""Production-wire characterizations for the Issues refactor (#139)."""

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import NamedTuple
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, event, select, text
from sqlalchemy.orm import Session

from app import cache
from app.models import (
    ApprovalRequest,
    Channel,
    ChannelMember,
    EventRecord,
    Issue,
    IssueAgentSharing,
    IssueComment,
    IssueThread,
    KanbanTask,
    Node,
    ResourceGrant,
    User,
    Workspace,
    WorkspaceMember,
    WorkspaceMembership,
)
from app.services import agent_stream, cloud_agent
from tests.characterization_helpers import (
    join_share_guest as _guest, machine, published_share as _published, saved,
    share_token as _token, sign_in,  # noqa: F401
)
from tests.test_visibility import no_push  # noqa: F401


def url(ws, suffix=""):
    return f"/v1/issues{suffix}?network={ws['id']}"


def create(client, ws, headers, title="Inspect checkout", **fields):
    return saved(client.post(url(ws), headers=headers, json={"title": title, **fields}))


def add_agent(client, ws, issue_id, headers):
    saved(client.post(url(ws, f"/{issue_id}/participants"), headers=headers,
                      json={"participants": [{"kind": "agent", "id": "agent-alpha"}]}))


def comment(client, ws, issue_id, headers, content, **fields):
    return client.post(url(ws, f"/{issue_id}/comments"), headers=headers, json={"content": content, **fields})


def test_a_jam_guest_and_a_room_scoped_device_cannot_read_workspace_issues(client, db, sign_in):
    jam = _published(client)
    ws = {"id": jam["workspaceId"], "token": jam["token"]}
    issue = create(client, ws, machine(ws), source="openagents:pr-reviewer")
    guest = _guest(client, _token(jam))
    assert client.get(f"/v1/guest-links/public/{_token(jam)}",
                      headers={"X-Guest-Session": guest["session"]}).status_code == 200
    db.add_all([
        Node(workspace_id=ws["id"], node_key="guest-device", token="scoped-device-token",
             scope_channel=jam["channel"]["name"], scope_agent="pr-reviewer"),
        Node(workspace_id=ws["id"], node_key="member-device", token="unscoped-device-token"),
    ])
    db.commit()
    outsider = sign_in(ws, "outsider")
    # Remove the membership; the bearer is valid and still identifies the same person.
    user = db.scalar(select(User).where(User.email == "outsider@issue.test"))
    db.execute(delete(WorkspaceMembership).where(WorkspaceMembership.user_id == user.id))
    db.commit()
    for credential in (
        {},
        outsider | machine(ws),
        {"X-Guest-Session": guest["session"]},
        {"X-Workspace-Token": "scoped-device-token"},
    ):
        for route in ("", f"/{issue['number']}", "/boards", "/labels", "/board-version"):
            assert client.get(url(ws, route) + ("&board=team" if route == "/board-version" else ""), headers=credential).status_code == 403, route
        assert comment(client, ws, issue["id"], credential, "No issue access").status_code == 403
    node = {"X-Workspace-Token": "unscoped-device-token"}
    assert saved(client.get(url(ws, f"/{issue['number']}"), headers=node))["created_by"] == "openagents:pr-reviewer"
    assert saved(comment(client, ws, issue["id"], node, "Allowed machine", source="openagents:pr-reviewer"))[
        "author"
    ] == "openagents:pr-reviewer"


class WorkState(NamedTuple):
    status: str
    comments: int
    work_rooms: int
    links: int
    room_posts: int


@contextmanager
def committed_work(db, ws, issue_id, on_change=None):
    """Read committed domain data on a separate connection at each request commit."""
    engine = db.get_bind()
    states = []

    def record(session):
        if session.get_bind() is not engine or session.in_nested_transaction():
            return
        with Session(engine) as other:
            names = other.scalars(select(Channel.name).where(
                Channel.workspace_id == ws["id"], Channel.name.startswith("issue-work-")
            )).all()
            state = WorkState(
                other.get(Issue, issue_id).status,
                len(other.scalars(select(IssueComment.id).where(IssueComment.issue_id == issue_id)).all()),
                len(names),
                len(other.scalars(select(IssueThread.channel_id).where(IssueThread.issue_id == issue_id)).all()),
                len(other.scalars(select(EventRecord.id).where(
                    EventRecord.network_id == ws["id"], EventRecord.type == "workspace.message.posted",
                    EventRecord.target.in_([f"channel/{name}" for name in names]),
                )).all()),
            )
        if not states or states[-1] != state:
            states.append(state)
            if on_change is not None:
                on_change(state)

    event.listen(Session, "after_commit", record)
    try:
        yield states
    finally:
        event.remove(Session, "after_commit", record)


DISPATCH_FAILED = (
    "Your comment was saved, but the agent request could not be delivered. "
    "Check the linked work before trying again."
)


@pytest.mark.parametrize("deleted_after", [
    WorkState("open", 1, 0, 0, 0),
    WorkState("open", 1, 1, 1, 0),
], ids=["comment-commit", "link-commit"])
@pytest.mark.smoke
def test_issue_work_rechecks_workspace_access_after_each_commit(
    client, db, workspace, sign_in, monkeypatch, deleted_after
):
    member = sign_in(workspace, "member")
    issue_id = create(client, workspace, member)["id"]
    add_agent(client, workspace, issue_id, member)
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    changes = []

    def delete_workspace(state):
        if state == deleted_after:
            response = client.patch(f"/v1/workspaces/{workspace['id']}", headers=machine(workspace),
                                    json={"status": "deleted"})
            changes.append(response.status_code)

    content = "@agent-alpha Check the receipt"
    with committed_work(db, workspace, issue_id, delete_workspace) as states:
        data = saved(comment(client, workspace, issue_id, member, content))

    db.expire_all()
    assert changes == [200]
    assert db.get(Workspace, workspace["id"]).status == "deleted"
    assert states[-1] == deleted_after
    assert db.get(IssueComment, data["id"]).content == content
    assert data["dispatch_error"] == DISPATCH_FAILED
    assert "channel_name" not in data
    wake.assert_not_awaited()


def reject_issue_work_post(db):
    with db.get_bind().begin() as connection:
        connection.execute(text("""
            CREATE TRIGGER reject_issue_work_post BEFORE INSERT ON events
            WHEN NEW.type = 'workspace.message.posted' AND NEW.target LIKE 'channel/issue-work-%'
            BEGIN SELECT RAISE(ABORT, 'issue work post rejected by test'); END
        """))


def make_agent_private(db, ws):
    db.get(WorkspaceMember, (ws["id"], "agent-alpha")).owner_email = "owner@issue.test"
    db.execute(delete(ResourceGrant).where(
        ResourceGrant.workspace_id == ws["id"],
        ResourceGrant.resource_kind == "agent",
        ResourceGrant.resource_id == "agent-alpha",
    ))
    db.commit()


def request_access(client, ws, issue_id, headers):
    view = saved(client.get(url(ws, f"/{issue_id}"), headers=headers))
    return next(p["request_access"] for p in view["participants"] if p["source"] == "openagents:agent-alpha")


@pytest.mark.parametrize("reject_kickoff", [False, True])
@pytest.mark.smoke
def test_new_work_saves_comment_room_link_kickoff_and_progress_separately(
    client, db, workspace, sign_in, monkeypatch, reject_kickoff
):
    member = sign_in(workspace, "member")
    issue = create(client, workspace, member, description="Diagnostic context")
    iid = issue["id"]
    add_agent(client, workspace, iid, member)
    add_agent(client, workspace, iid, member)
    wake = AsyncMock()
    published = []
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    monkeypatch.setattr(cache, "publish_event", lambda channel, payload: published.append((channel, payload)))
    if not reject_kickoff:
        other_device = Node(workspace_id=workspace["id"], node_key="other-device", token="other-agent-token")
        db.add(other_device)
        db.flush()
        db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta", node_id=other_device.id))
        db.commit()
    if reject_kickoff:
        reject_issue_work_post(db)
    db.get(Issue, iid).kanban_position = 42
    db.commit()
    with committed_work(db, workspace, iid) as states:
        data = saved(comment(client, workspace, iid, member, "@agent-alpha Check the receipt"))
    expected = [WorkState("open", 1, 0, 0, 0), WorkState("open", 1, 1, 0, 0),
                WorkState("open", 1, 1, 1, 0)]
    assert states[:3] == expected
    db.expire_all()
    linked = db.scalar(select(Channel).join(IssueThread).where(IssueThread.issue_id == iid))
    assert linked.name.startswith("issue-work-") and linked.visibility == "public"
    assert db.get(IssueComment, data["id"]).content == "@agent-alpha Check the receipt"
    hints = [json.loads(payload) for channel, payload in published
             if channel == agent_stream.wake_channel(workspace["id"])]
    assert not any(channel == f"ws:{workspace['id']}:events" for channel, _ in published)
    if reject_kickoff:
        assert hints == []
        assert states == expected
        assert data["dispatch_error"] == DISPATCH_FAILED
        assert "channel_name" not in data
        assert db.get(Issue, iid).kanban_position == 42
        wake.assert_not_awaited()
        return
    assert states[3:] == [WorkState("open", 1, 1, 1, 1), WorkState("in_progress", 1, 1, 1, 1)]
    assert hints == [{"m": ["human:member@issue.test"]}]
    assert data["channel_name"] == linked.name and "dispatch_error" not in data
    wake.assert_awaited_once()
    delivery = wake.await_args.args[1]
    stored_post = db.get(EventRecord, delivery["id"])
    assert stored_post.target == f"channel/{linked.name}"
    assert stored_post.metadata_["target_agents"] == ["agent-alpha"]
    assert stored_post.metadata_["blocked_agents"] == []
    assert "Requested work: @agent-alpha Check the receipt" in stored_post.payload["content"]
    assert "Diagnostic context" in stored_post.payload["content"]
    with Session(db.get_bind()) as reader:
        assert (reader.get(Issue, iid).status, reader.get(Issue, iid).kanban_position) == ("in_progress", None)
    assert db.scalars(select(KanbanTask).where(KanbanTask.issue_id == iid)).all() == []
    poll = {"network": workspace["id"], "type": "workspace.message.posted"}
    agent_page = saved(client.get("/v1/events", headers=machine(workspace),
                                  params=poll | {"target_agents": "agent-alpha"}))
    assert [row["id"] for row in agent_page["events"]] == [stored_post.id]
    assert agent_page["next_cursor"] == stored_post.id
    for credential in (machine(workspace), {"X-Workspace-Token": other_device.token}):
        other_page = saved(client.get("/v1/events", headers=credential,
                                      params=poll | {"target_agents": "agent-beta"}))
        assert other_page["events"] == []

    saved(client.patch(url(workspace, f"/{iid}"), headers=member, json={"status": "open"}))
    db.expire_all()
    db.get(Issue, iid).kanban_position = 81
    db.commit()
    with committed_work(db, workspace, iid) as continued:
        result = saved(comment(client, workspace, iid, member, "@agent-alpha Continue here"))
    assert result["channel_name"] == linked.name
    with Session(db.get_bind()) as reader:
        assert (reader.get(Issue, iid).status, reader.get(Issue, iid).kanban_position) == ("in_progress", None)
    # The existing status-history row from PATCH remains; the automatic progress change adds none.
    assert continued == [WorkState("open", 3, 1, 1, 1), WorkState("open", 3, 1, 1, 2),
                         WorkState("in_progress", 3, 1, 1, 2)]
    assert wake.await_count == 2
    assert db.get(EventRecord, wake.await_args.args[1]["id"]).payload["content"] == "@agent-alpha Continue here"


@pytest.mark.parametrize("failure", ["continue", "create-room"])
@pytest.mark.smoke
def test_failed_issue_work_keeps_only_the_new_comment(client, db, workspace, sign_in, monkeypatch, failure):
    member = sign_in(workspace, "member")
    iid = create(client, workspace, member)["id"]
    add_agent(client, workspace, iid, member)
    if failure == "continue":
        room = Channel(workspace_id=workspace["id"], name="issue-work-existing", visibility="public")
        db.add(room)
        db.flush()
        db.add(ChannelMember(channel_id=room.id, agent_name="agent-alpha"))
        db.commit()
        saved(client.post(url(workspace, f"/{iid}/links"), headers=member, json={"channel_name": room.name}))
        reject_issue_work_post(db)
        before = WorkState("open", 0, 1, 1, 0)
    else:
        with db.get_bind().begin() as connection:
            connection.execute(text("""
                CREATE TRIGGER reject_issue_work_room BEFORE INSERT ON channels
                WHEN NEW.name LIKE 'issue-work-%'
                BEGIN SELECT RAISE(ABORT, 'issue work room rejected by test'); END
            """))
        before = WorkState("open", 0, 0, 0, 0)
    wake = AsyncMock()
    hints = []
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    monkeypatch.setattr(cache, "publish_event", lambda channel, payload: hints.append(channel))
    events = select(EventRecord.id).where(EventRecord.network_id == workspace["id"])
    existing_events = set(db.scalars(events))
    content = "@agent-alpha Please investigate"
    with committed_work(db, workspace, iid) as states:
        result = saved(comment(client, workspace, iid, member, content))
    assert states == [before._replace(comments=1)]
    assert result["dispatch_error"] == DISPATCH_FAILED and "channel_name" not in result
    assert db.get(IssueComment, result["id"]).content == content
    assert set(db.scalars(events)) == existing_events
    assert agent_stream.wake_channel(workspace["id"]) not in hints
    wake.assert_not_awaited()


def test_machine_human_source_starts_issue_work_without_the_human_request_right(
    client, db, workspace, sign_in, monkeypatch
):
    sign_in(workspace, "owner")
    asker = sign_in(workspace, "asker")
    make_agent_private(db, workspace)
    iid = create(client, workspace, asker)["id"]
    add_agent(client, workspace, iid, asker)
    assert request_access(client, workspace, iid, asker) == "no"
    wake = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)

    with committed_work(db, workspace, iid) as states:
        result = saved(comment(client, workspace, iid, machine(workspace), "@agent-alpha Machine request",
                               source="human:asker@issue.test"))
    assert states[:3] == [WorkState("open", 1, 0, 0, 0), WorkState("open", 1, 1, 0, 0),
                          WorkState("open", 1, 1, 1, 0)]
    assert states[3:] == [WorkState("open", 1, 1, 1, 2), WorkState("in_progress", 1, 1, 1, 2)]
    assert result["author"] == "human:asker@issue.test" and "dispatch_error" not in result
    assert result["channel_name"].startswith("issue-work-")
    wake.assert_awaited_once()
    post = db.get(EventRecord, wake.await_args.args[1]["id"])
    assert post.target == f"channel/{result['channel_name']}"
    assert "Requested work: @agent-alpha Machine request" in post.payload["content"]
    assert post.metadata_["target_agents"] == ["__no_response__"]


def test_denied_request_keeps_comment_and_approval_is_a_separate_room_effect(
    client, db, workspace, sign_in, monkeypatch
):
    owner = sign_in(workspace, "owner")
    asker = sign_in(workspace, "asker")
    issue = create(client, workspace, owner)
    iid = issue["id"]
    make_agent_private(db, workspace)
    add_agent(client, workspace, iid, owner)
    saved(client.post(url(workspace, f"/{iid}/participants"), headers=owner,
                      json={"participants": [{"kind": "human", "id": "asker@issue.test"}]}))
    sharing_url = url(workspace, f"/{iid}/my-agent-sharing")
    saved(client.patch(sharing_url, headers=owner, json={"mode": "yes"}))
    assert request_access(client, workspace, iid, asker) == "yes"
    approved = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", approved)
    engine = db.get_bind()
    seen = []

    def revoke_sharing_after_the_comment_is_visible(state):
        if not state.comments or seen:
            return
        with engine.begin() as other:
            seen.extend(other.scalars(select(IssueComment.content).where(IssueComment.issue_id == iid)))
            changed = other.execute(IssueAgentSharing.__table__.update().where(
                IssueAgentSharing.issue_id == iid,
                IssueAgentSharing.owner_email == "owner@issue.test",
                IssueAgentSharing.mode == "yes",
            ).values(mode="no"))
            assert changed.rowcount == 1

    with committed_work(db, workspace, iid, on_change=revoke_sharing_after_the_comment_is_visible) as denied:
        response = saved(comment(client, workspace, iid, asker, "@agent-alpha Is this reproducible?"))
    assert seen == ["@agent-alpha Is this reproducible?"]
    assert denied == [WorkState("open", 1, 0, 0, 0)]
    assert request_access(client, workspace, iid, asker) == "no"
    assert response["dispatch_error"] == (
        "Your comment was posted, but agent-alpha wasn’t asked to work. "
        "Ask Owner to enable sharing or require approval in this issue’s Details."
    )
    assert "channel_name" not in response
    approved.assert_not_awaited()

    assert saved(client.patch(sharing_url, headers=owner, json={"mode": "approval"})) == {"mode": "approval"}
    with committed_work(db, workspace, iid) as held:
        result = saved(comment(client, workspace, iid, asker, "@agent-alpha Please investigate"))
    assert held[0] == WorkState("open", 2, 0, 0, 0)
    assert held[1] == WorkState("open", 2, 1, 0, 0)
    assert held[2] == WorkState("open", 2, 1, 1, 0)
    assert held[3:] == [WorkState("open", 2, 1, 1, 2), WorkState("in_progress", 2, 1, 1, 2)]
    db.expire_all()
    card = db.scalar(select(ApprovalRequest).where(ApprovalRequest.workspace_id == workspace["id"]))
    assert (card.kind, card.status, card.assignee_email, card.channel_name) == (
        "issue_agent_request", "pending", "owner@issue.test", result["channel_name"],
    )
    assert approved.await_args.args[1]["metadata"]["target_agents"] == ["__no_response__"]
    discussion = saved(client.get(url(workspace, f"/{iid}"), headers=owner))["comments"]
    assert [item["id"] for item in discussion if item["kind"] == "approval"] == [card.id]
    assert client.post(f"/v1/approvals/{card.id}/approve", headers=asker,
                       json={"network": workspace["id"]}).status_code == 403
    approved.reset_mock()
    saved(client.post(f"/v1/approvals/{card.id}/approve", headers=owner, json={"network": workspace["id"]}))
    db.refresh(card)
    assert card.status == "approved"
    event_row = db.get(EventRecord, card.resolution_event_id)
    assert event_row.metadata_["target_agents"] == ["agent-alpha"]
    assert approved.await_args.args[1]["id"] == card.resolution_event_id


@pytest.mark.smoke
def test_issue_read_merges_history_by_time_then_id_and_copies_a_result_once(client, db, workspace, sign_in):
    """Cross-module smoke for saved replies and Approval cards in the same discussion."""
    member = sign_in(workspace, "reader")
    issue = create(client, workspace, member)
    iid = issue["id"]
    at = datetime(2026, 2, 10, 9, tzinfo=timezone.utc)
    work = Channel(workspace_id=workspace["id"], name="historical-work", visibility="public")
    public_room = Channel(workspace_id=workspace["id"], name="linked-chat", visibility="public", is_channel=True)
    db.add_all([work, public_room])
    db.commit()
    links = url(workspace, f"/{iid}/links")
    saved(client.post(links, headers=member, json={"channel_name": work.name}))
    saved(client.post(links, headers=member, json={"channel_name": public_room.name}))
    db.get(Issue, iid).updated_at = at
    db.commit()
    original_link_at = db.get(IssueThread, (iid, work.id)).created_at
    saved(client.post(links, headers=member, json={"channel_name": work.name}))
    db.expire_all()
    assert db.get(Issue, iid).updated_at > at
    assert db.get(IssueThread, (iid, work.id)).created_at == original_link_at
    db.add_all([
        IssueComment(id="b-comment", issue_id=iid, author="human:reader@issue.test",
                     kind="comment", content="My note", created_at=at),
        ApprovalRequest(id="c-approval", workspace_id=workspace["id"], channel_name=work.name,
                        requested_by="agent-alpha", kind="issue_agent_request", action="Review", created_at=at),
    ])
    for name, kind, origin in (
        ("a-reply", "chat", work), ("hidden-thinking", "thinking", work), ("not-work", "chat", public_room),
    ):
        db.add(EventRecord(id=name, network_id=workspace["id"], target=f"channel/{origin.name}",
                           source="openagents:agent-alpha", type="workspace.message.posted",
                           timestamp=int(at.timestamp() * 1000), payload={"content": name, "message_type": kind}))
    db.commit()
    detail = saved(client.get(url(workspace, f"/{issue['number']}"), headers=member))
    assert [(c["id"], c["kind"]) for c in detail["comments"]] == [
        ("a-reply", "result"), ("b-comment", "comment"), ("c-approval", "approval"),
    ]
    assert detail["comments"][0]["reply_channel_name"] == work.name
    assert [row["channel_name"] for row in detail["threads"]] == [work.name, public_room.name]

    first = saved(comment(client, workspace, issue["number"], member, "ignored copy text", source_event_id="a-reply"))
    repeated = saved(comment(client, workspace, iid, member, "", source_event_id="a-reply"))
    assert first == repeated
    assert (first["author"], first["source_event_id"], first["kind"], first["content"]) == (
        "openagents:agent-alpha", "a-reply", "result", "a-reply",
    )
    db.expire_all()
    assert db.scalars(select(IssueComment.id).where(
        IssueComment.issue_id == iid, IssueComment.source_event_id == "a-reply"
    )).all() == [first["id"]]
    reread = saved(client.get(url(workspace, f"/{iid}"), headers=member))
    assert reread["status"] == "open"
    assert [(c["id"], c["kind"]) for c in reread["comments"]] == [
        ("b-comment", "comment"), ("c-approval", "approval"), (first["id"], "result"),
    ]
    assert reread["comments"][-1]["reply_channel_name"] == work.name
    listing = saved(client.get(url(workspace), headers=member))
    assert listing["issues"][0]["comment_count"] == 2
