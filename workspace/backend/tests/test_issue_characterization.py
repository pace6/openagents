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
from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import (
    ApprovalRequest,
    Channel,
    EventRecord,
    Issue,
    IssueAgentSharing,
    IssueBoard,
    IssueComment,
    IssueThread,
    Node,
    NotificationRecord,
    ResourceGrant,
    User,
    WorkspaceMember,
    WorkspaceMembership,
)
from app.services import agent_stream, bot_issues, cloud_agent
from tests.test_bot_tools import ASKER, _team
from tests.test_share_links import _guest, _published, _token
from tests.test_visibility import no_push  # noqa: F401


def url(ws, suffix=""):
    return f"/v1/issues{suffix}?network={ws['id']}"


def machine(ws):
    return {"X-Workspace-Token": ws["token"]}


def saved(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.fixture
def sign_in(db, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "issue-wire-test-secret-at-least-32-bytes")

    def sign_in(ws, name, role="member"):
        email = f"{name}@issue.test"
        user = User(email=email, display_name=name.title())
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=ws["id"], user_id=user.id, role=role))
        db.commit()
        token, _ = mint_workspace_session(
            {"email": email, "display_name": user.display_name, "email_verified": True}
        )
        return {"Authorization": f"Bearer {token}"}

    return sign_in


def create(client, ws, headers, title="Inspect checkout", **fields):
    return saved(client.post(url(ws), headers=headers, json={"title": title, **fields}))


def add_agent(client, ws, issue_id, headers):
    saved(client.post(url(ws, f"/{issue_id}/participants"), headers=headers,
                      json={"participants": [{"kind": "agent", "id": "agent-alpha"}]}))


def comment(client, ws, issue_id, headers, content, **fields):
    return client.post(url(ws, f"/{issue_id}/comments"), headers=headers, json={"content": content, **fields})


def test_signed_member_viewer_and_machine_read_the_issue_views(client, db, workspace, sign_in):
    member = sign_in(workspace, "member")
    viewer = sign_in(workspace, "viewer", "viewer")
    trusted = machine(workspace)
    issue = create(client, workspace, member, "100%_ready", assignee="human:member@issue.test",
                   source="openagents:spoofed")
    assert issue["created_by"] == "human:member@issue.test"
    iid = issue["id"]
    saved(client.patch(url(workspace, f"/{iid}"), headers=member, json={"labels": ["Release"]}))
    stored = saved(comment(client, workspace, iid, member, "Please check the release."))
    saved(comment(client, workspace, iid, trusted, "Posted by a bot.", source="openagents:agent-alpha"))
    create(client, workspace, member, "100Xready")
    assert db.scalars(select(NotificationRecord).where(
        NotificationRecord.channel_name == f"issue:{iid}"
    )).all() == []

    for credential, may_drag, may_delete in ((member, True, True), (viewer | trusted, False, False),
                                              (trusted, True, False)):
        listing = saved(client.get(url(workspace) + "&kanban=true&board=team&per_column=true&q=%25_",
                                   headers=credential))
        (row,) = listing["issues"]
        assert (row["id"], row["number"], row["can_drag"], row["can_delete"]) == (
            iid, issue["number"], may_drag, may_delete
        )
        assert listing["next_offset"] is None and listing["next_in_column"] == {}
        detail = saved(client.get(url(workspace, f"/{issue['number']}"), headers=credential))
        assert detail["id"] == iid and detail["can_delete"] is may_delete
        assert detail["threads"] == []
        assert [(row["id"], row["content"]) for row in detail["comments"] if row["kind"] == "comment"][0] == (
            stored["id"], "Please check the release."
        )
        assert detail["comments"][-1]["author"] == "openagents:agent-alpha"
        assert saved(client.get(url(workspace, "/boards"), headers=credential))["boards"][0] == {
            "id": "team", "name": "Team issues", "default": True, "active_count": 2, "can_manage": False,
        }
        assert saved(client.get(url(workspace, "/labels"), headers=credential)) == {"labels": ["Release"]}
        assert saved(client.get(url(workspace, "/board-version") + "&board=team",
                                headers=credential))["version"].startswith("2/")

    mine = saved(client.get(url(workspace) + "&assigned_to_me=true&active_only=true", headers=member))
    assert [row["id"] for row in mine["issues"]] == [iid]
    unsigned_mine = client.get(url(workspace) + "&assigned_to_me=true", headers=trusted)
    assert (unsigned_mine.status_code, unsigned_mine.json()["detail"]) == (401, "Sign in to view issues assigned to you")
    unbound_lane = client.get(url(workspace) + "&per_column=true", headers=member)
    assert (unbound_lane.status_code, unbound_lane.json()["detail"]) == (422, "Column pagination requires a Kanban board")

    writes = (
        ("POST", "", {"title": "Denied"}),
        ("POST", "/boards", {"name": "Denied"}),
        ("PATCH", f"/{iid}", {"title": "Denied"}),
        ("DELETE", f"/{iid}", None),
        ("POST", f"/{iid}/move", {"board": "team", "status": "closed"}),
        ("POST", f"/{iid}/links", {"channel_name": workspace["channel"]["name"]}),
        ("POST", f"/{iid}/comments", {"content": "Denied"}),
        ("POST", f"/{iid}/participants", {"participants": [{"kind": "agent", "id": "agent-alpha"}]}),
        ("POST", f"/{iid}/participants/remove", {"kind": "agent", "id": "agent-alpha"}),
        ("PATCH", f"/{iid}/my-agent-sharing", {"mode": "yes"}),
    )
    for method, route, body in writes:
        failure = client.request(method, url(workspace, route), headers=viewer | trusted, json=body)
        assert (failure.status_code, failure.json()["detail"]) == (
            403, "You do not have access to this action in this workspace"
        ), route
    db.expire_all()
    assert db.get(Issue, iid).title == "100%_ready"
    assert len(db.scalars(select(IssueComment).where(IssueComment.issue_id == iid)).all()) == 3
    assert db.scalars(select(IssueAgentSharing)).all() == []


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


def test_board_and_issue_writes_keep_the_human_and_machine_rules(client, db, workspace, sign_in):
    member = sign_in(workspace, "member")
    peer = sign_in(workspace, "peer")
    admin = sign_in(workspace, "admin", "admin")
    trusted = machine(workspace)
    board_route = url(workspace, "/boards")
    refused = client.post(board_route, headers=trusted, json={"name": "No machine board"})
    assert (refused.status_code, refused.json()["detail"]) == (403, "Sign in to create an issue board")
    board = saved(client.post(board_route, headers=member, json={"name": "  Release  work  "}))
    board_id = board["id"]
    assert board["name"] == "Release work" and board["created_by"] == "human:member@issue.test"
    assert client.post(board_route, headers=member, json={"name": "release WORK"}).status_code == 409
    assert client.post(board_route, headers=member, json={"name": "Team issues"}).status_code == 409
    assert client.patch(url(workspace, f"/boards/{board_id}"), headers=peer,
                        json={"name": "Denied"}).status_code == 403
    assert client.delete(url(workspace, f"/boards/{board_id}"), headers=trusted).status_code == 403
    assert saved(client.patch(url(workspace, f"/boards/{board_id}"), headers=admin,
                              json={"name": "Shipping"})) == {"id": board_id, "name": "Shipping"}
    first = create(client, workspace, member, "First", board_id=board_id)
    second = create(client, workspace, member, "Second", board_id=board_id)
    assert (first["number"], second["number"]) == (1, 2)
    assert db.get(IssueBoard, board_id).name == "Shipping"

    saved(client.post(url(workspace, f"/{second['id']}/move"), headers=member, json={
        "board": board_id, "status": "open", "before": first["id"],
    }))
    ranked = saved(client.get(url(workspace) + f"&board={board_id}&kanban=true&per_column=true&limit=1",
                              headers=member))
    assert [row["id"] for row in ranked["issues"]] == [second["id"]]
    assert ranked["next_in_column"] == {"open": first["id"]}
    assert db.get(Issue, second["id"]).kanban_position is not None

    assert saved(client.delete(url(workspace, f"/boards/{board_id}"), headers=admin)) == {
        "id": board_id, "deleted": True, "moved_issues": 2,
    }
    db.expire_all()
    assert db.get(IssueBoard, board_id) is None
    for card in (first, second):
        stored = db.get(Issue, card["id"])
        assert (stored.number, stored.board_id, stored.kanban_position) == (card["number"], None, None)
    assert client.delete(url(workspace, f"/{first['id']}"), headers=trusted).status_code == 403
    assert saved(client.delete(url(workspace, f"/{first['id']}"), headers=member)) == {
        "id": first["id"], "deleted": True,
    }
    db.expire_all()
    assert db.get(Issue, first["id"]) is None


class WorkState(NamedTuple):
    status: str
    comments: int
    work_rooms: int
    links: int
    room_posts: int


@contextmanager
def committed_work(db, ws, issue_id):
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

    event.listen(Session, "after_commit", record)
    try:
        yield states
    finally:
        event.remove(Session, "after_commit", record)


@pytest.mark.parametrize("reject_kickoff", [False, True])
def test_new_work_saves_comment_room_link_kickoff_and_progress_separately(
    client, db, workspace, sign_in, monkeypatch, reject_kickoff
):
    member = sign_in(workspace, "member")
    issue = create(client, workspace, member, description="Diagnostic context")
    iid = issue["id"]
    add_agent(client, workspace, iid, member)
    wake = AsyncMock()
    published = []
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", wake)
    monkeypatch.setattr(cache, "publish_event", lambda channel, payload: published.append((channel, payload)))
    if reject_kickoff:
        # A failed event INSERT must leave the already committed room and link intact.
        with db.get_bind().begin() as connection:
            connection.execute(text("""
                CREATE TRIGGER reject_issue_kickoff BEFORE INSERT ON events
                WHEN NEW.type = 'workspace.message.posted' AND NEW.target LIKE 'channel/issue-work-%'
                BEGIN SELECT RAISE(ABORT, 'issue kickoff rejected by test'); END
            """))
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
        assert data["dispatch_error"] == (
            "Your comment was saved, but the agent request could not be delivered. Check the linked work before trying again."
        )
        assert "channel_name" not in data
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
    assert "Requested work: @agent-alpha Check the receipt" in stored_post.payload["content"]
    assert "Diagnostic context" in stored_post.payload["content"]
    assert db.get(Issue, iid).status == "in_progress"
    agent_page = saved(client.get("/v1/events", headers=machine(workspace), params={
        "network": workspace["id"], "type": "workspace.message.posted", "target_agents": "agent-alpha",
    }))
    assert [row["id"] for row in agent_page["events"]] == [stored_post.id]
    assert agent_page["next_cursor"] == stored_post.id

    saved(client.patch(url(workspace, f"/{iid}"), headers=member, json={"status": "open"}))
    with committed_work(db, workspace, iid) as continued:
        result = saved(comment(client, workspace, iid, member, "@agent-alpha Continue here"))
    assert result["channel_name"] == linked.name
    # The existing status-history row from PATCH remains; the automatic progress change adds none.
    assert continued == [WorkState("open", 3, 1, 1, 1), WorkState("open", 3, 1, 1, 2),
                         WorkState("in_progress", 3, 1, 1, 2)]
    assert wake.await_count == 2
    assert db.get(EventRecord, wake.await_args.args[1]["id"]).payload["content"] == "@agent-alpha Continue here"


def test_denied_request_keeps_comment_and_approval_is_a_separate_room_effect(
    client, db, workspace, sign_in, monkeypatch
):
    owner = sign_in(workspace, "owner")
    asker = sign_in(workspace, "asker")
    issue = create(client, workspace, owner)
    iid = issue["id"]
    agent = db.get(WorkspaceMember, (workspace["id"], "agent-alpha"))
    agent.owner_email = "owner@issue.test"
    db.execute(delete(ResourceGrant).where(
        ResourceGrant.workspace_id == workspace["id"],
        ResourceGrant.resource_kind == "agent",
        ResourceGrant.resource_id == "agent-alpha",
    ))
    db.commit()
    add_agent(client, workspace, iid, owner)
    approved = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", approved)
    engine = db.get_bind()
    when_checked = []

    def see_request_preference(_conn, _cursor, stmt, _params, _context, _executemany):
        if stmt.startswith("SELECT") and "FROM issue_agent_sharing" in stmt:
            with Session(engine) as other:
                when_checked.extend(other.scalars(select(IssueComment.content).where(
                    IssueComment.issue_id == iid
                )).all())

    event.listen(engine, "before_cursor_execute", see_request_preference)
    try:
        with committed_work(db, workspace, iid) as denied:
            response = saved(comment(client, workspace, iid, asker, "@agent-alpha Is this reproducible?"))
    finally:
        event.remove(engine, "before_cursor_execute", see_request_preference)
    assert denied == [WorkState("open", 1, 0, 0, 0)]
    assert when_checked == ["@agent-alpha Is this reproducible?"]
    assert response["dispatch_error"] == (
        "Your comment was posted, but agent-alpha wasn’t asked to work. "
        "Ask Owner to enable sharing or require approval in this issue’s Details."
    )
    assert "channel_name" not in response
    approved.assert_not_awaited()

    assert saved(client.patch(url(workspace, f"/{iid}/my-agent-sharing"), headers=owner,
                              json={"mode": "approval"})) == {"mode": "approval"}
    roster = saved(client.post(url(workspace, f"/{iid}/participants"), headers=owner,
                               json={"participants": [{"kind": "human", "id": "asker@issue.test"}]}))["participants"]
    assert {person["source"] for person in roster} == {
        "human:asker@issue.test", "human:owner@issue.test", "openagents:agent-alpha",
    }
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


def test_issue_read_merges_history_by_time_then_id_and_copies_a_result_once(client, db, workspace, sign_in):
    member = sign_in(workspace, "reader")
    issue = create(client, workspace, member)
    iid = issue["id"]
    at = datetime(2026, 2, 10, 9, tzinfo=timezone.utc)
    work = Channel(workspace_id=workspace["id"], name="historical-work", visibility="public")
    public_room = Channel(workspace_id=workspace["id"], name="linked-chat", visibility="public", is_channel=True)
    db.add_all([work, public_room])
    db.commit()
    for room in (work, public_room):
        for _ in range(2):
            assert saved(client.post(url(workspace, f"/{iid}/links"), headers=member,
                                     json={"channel_name": room.name}))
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
    assert [(c["id"], c["kind"]) for c in reread["comments"]] == [
        ("b-comment", "comment"), ("c-approval", "approval"), (first["id"], "result"),
    ]
    assert reread["comments"][-1]["reply_channel_name"] == work.name
    listing = saved(client.get(url(workspace), headers=member))
    assert listing["issues"][0]["comment_count"] == 2


@pytest.mark.parametrize("transport", ["mcp", "run-json", "network"])
def test_the_six_bot_issue_tools_keep_their_wire_and_persistence(client, db, workspace, sign_in, transport):
    sign_in(workspace, "member")
    cfg = _team(db, workspace)
    reference = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    device = Node(workspace_id=workspace["id"], node_key="issue-device", token="issue-device-token")
    db.add(device)
    db.flush()
    db.get(WorkspaceMember, (workspace["id"], "nok")).node_id = device.id
    db.commit()

    if transport == "network":
        network_url = f"/v1/bot-tools/agent?network={workspace['id']}"
        wrong_agent = {"tool": "workspace_list_boards", "args": {}, "agent_name": "agent-alpha", "channel": "general"}
        mismatch = client.post(network_url, headers={"X-Workspace-Token": "issue-device-token"}, json=wrong_agent)
        assert (mismatch.status_code, mismatch.json()["detail"]) == (403, "This computer does not run that agent")
        # A shared credential does not require the submitted agent to belong to a particular device.
        assert saved(client.post(network_url, headers=machine(workspace), json=wrong_agent))["ok"] is True

    def call(name, args, credential=True):
        if transport == "mcp":
            response = client.post("/v1/mcp/bot", headers={"Authorization": f"Bearer {reference}"} if credential else {},
                                   json={"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                         "params": {"name": name, "arguments": args}})
            assert response.status_code == 200, response.text
            wire = response.json()
            assert wire["jsonrpc"] == "2.0" and wire["id"] == 7
            result = wire["result"]
            return not result["isError"], result["content"][0]["text"]
        if transport == "run-json":
            response = client.post("/v1/bot-tools", json={"tool": name, "args": args,
                                                          "reference": reference if credential else "invalid"})
        else:
            response = client.post(f"/v1/bot-tools/agent?network={workspace['id']}",
                                   headers={"X-Workspace-Token": "issue-device-token"} if credential else {},
                                   json={"tool": name, "args": args, "agent_name": "nok",
                                         "requester": ASKER, "channel": "general"})
            if not credential:
                assert response.status_code == 403
                return False, response.json()["detail"]
        data = saved(response)
        return data["ok"], data["text"]

    assert call("workspace_create_issue", {"title": "Refused"}, credential=False)[0] is False
    ok, opened = call("workspace_create_issue", {"title": "Review stock", "description": "All warehouses",
                                                 "board": "Shipping", "create_board": True, "assignee": "asker"})
    assert ok and 'Opened issue #1 "Review stock" on the new board "Shipping"' in opened
    ok, boards = call("workspace_list_boards", {})
    assert ok and "Team issues" in boards and "Shipping" in boards
    if transport == "network":
        assert boards == "Boards: Team issues; Shipping"
    else:
        assert "Team issues (id team)" in boards and "Shipping (id " in boards

    ok, moved = call("workspace_update_issue", {"number": 1, "status": "verifying"})
    assert ok and "open → verifying" in moved
    ok, listed = call("workspace_list_issues", {"board": "shipping", "assignee": "asker"})
    assert ok and "#1 Review stock | verifying | Shipping" in listed
    assert call("workspace_comment_issue", {"number": 1, "text": "Stock checked. @nok"})[0] is True
    ok, read = call("workspace_read_issue", {"number": 1})
    assert ok and read.startswith("#1 Review stock | verifying | Shipping")
    assert "All warehouses" in read and "Stock checked. @nok" in read
    assert "open → verifying" not in read
    assert call("workspace_read_issue", {"number": 2})[0] is False

    db.expire_all()
    issue = db.scalar(select(Issue).where(Issue.workspace_id == workspace["id"]))
    assert (issue.number, issue.created_by, issue.assignee, issue.status) == (
        1, "openagents:nok", f"human:{ASKER}", "verifying",
    )
    note = db.scalar(select(IssueComment).where(IssueComment.issue_id == issue.id, IssueComment.kind == "comment"))
    assert (note.author, note.content) == ("openagents:nok", "Stock checked. @nok")
    assert f"id {note.id}" in read
    assert db.scalar(select(Channel.name).join(IssueThread).where(IssueThread.issue_id == issue.id)) == "general"
    assert db.scalars(select(Channel).where(Channel.name.startswith("issue-work-"))).all() == []
    assert db.scalar(select(NotificationRecord.title).where(
        NotificationRecord.recipient_email == ASKER, NotificationRecord.channel_name == f"issue:{issue.id}"
    )) == "นก commented on Review stock"
