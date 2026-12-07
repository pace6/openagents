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
    ChannelMember,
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
    Workspace,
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
    if not reject_kickoff:
        other_device = Node(workspace_id=workspace["id"], node_key="other-device", token="other-agent-token")
        db.add(other_device)
        db.flush()
        db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta", node_id=other_device.id))
        db.commit()
    if reject_kickoff:
        reject_issue_work_post(db)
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
    with committed_work(db, workspace, iid) as continued:
        result = saved(comment(client, workspace, iid, member, "@agent-alpha Continue here"))
    assert result["channel_name"] == linked.name
    # The existing status-history row from PATCH remains; the automatic progress change adds none.
    assert continued == [WorkState("open", 3, 1, 1, 1), WorkState("open", 3, 1, 1, 2),
                         WorkState("in_progress", 3, 1, 1, 2)]
    assert wake.await_count == 2
    assert db.get(EventRecord, wake.await_args.args[1]["id"]).payload["content"] == "@agent-alpha Continue here"


@pytest.mark.parametrize("failure", ["continue", "create-room"])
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


@pytest.mark.parametrize(("content", "source"), [
    ("Examples use `@agent-alpha` as a handle.", None),
    ("```text\n@agent-alpha\n```", None),
    ("> @agent-alpha quoted request", None),
    ("@agent-alpha-longer investigate", None),
    ("Email agent-alpha@example.com or help@agent-alpha.test.", None),
    ("@agent-alpha investigate", "openagents:agent-beta"),
])
def test_passive_mentions_save_an_issue_comment_without_starting_work(
    client, db, workspace, sign_in, content, source
):
    member = sign_in(workspace, "member")
    iid = create(client, workspace, member)["id"]
    add_agent(client, workspace, iid, member)
    events = select(EventRecord.id).where(EventRecord.network_id == workspace["id"])
    existing_events = set(db.scalars(events))

    credential = machine(workspace) if source else member
    with committed_work(db, workspace, iid) as states:
        result = saved(comment(client, workspace, iid, credential, content, **({"source": source} if source else {})))
    assert states == [WorkState("open", 1, 0, 0, 0)]
    assert "channel_name" not in result and "dispatch_error" not in result
    stored = db.get(IssueComment, result["id"])
    assert (stored.author, stored.content) == (source or "human:member@issue.test", content)
    assert set(db.scalars(events)) == existing_events


def test_a_tombstone_blocks_a_tag_for_an_agent_in_a_linked_room(client, db, workspace, sign_in):
    member = sign_in(workspace, "member")
    room = workspace["channel"]["name"]
    iid = create(client, workspace, member, channel_name=room)["id"]
    assert request_access(client, workspace, iid, member) == "yes"
    assert saved(client.post(url(workspace, f"/{iid}/participants/remove"), headers=member,
                             json={"kind": "agent", "id": "agent-alpha"})) == {"removed": True}
    db.expire_all()
    assert db.get(Issue, iid).participants == [
        {"source": "openagents:agent-alpha", "name": "agent-alpha", "removed": True}
    ]
    view = saved(client.get(url(workspace, f"/{iid}"), headers=member))
    assert [thread["channel_name"] for thread in view["threads"]] == [room]
    assert all(p["source"] != "openagents:agent-alpha" for p in view["participants"])
    events = select(EventRecord.id).where(EventRecord.network_id == workspace["id"])
    existing_events = set(db.scalars(events))

    with committed_work(db, workspace, iid) as states:
        result = saved(comment(client, workspace, iid, member, "@agent-alpha Follow up"))
    assert states == [WorkState("open", 1, 0, 1, 0)]
    assert "channel_name" not in result and "dispatch_error" not in result
    assert db.get(IssueComment, result["id"]).content == "@agent-alpha Follow up"
    assert set(db.scalars(events)) == existing_events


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


def test_issue_read_merges_history_by_time_then_id_and_copies_a_result_once(client, db, workspace, sign_in):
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


@pytest.mark.parametrize("transport", ["network", "run-json", "mcp"])
def test_bot_issue_create_links_the_transport_room_but_always_says_it_linked(
    client, db, workspace, sign_in, transport
):
    sign_in(workspace, "member")
    cfg = _team(db, workspace)
    private = Channel(workspace_id=workspace["id"], name="owner-only", visibility="private",
                      owner_email="member@issue.test")
    db.add(private)
    db.commit()
    assert db.get(ChannelMember, (private.id, cfg.agent_name)) is None

    def create_in_context(context):
        name = "workspace_create_issue"
        args = {"title": "Compare counts", "room": private.name, "channel": private.name, "channel_name": private.name}
        if transport == "network":
            response = client.post(f"/v1/bot-tools/agent?network={workspace['id']}", headers=machine(workspace),
                                   json={"tool": name, "args": args, "agent_name": cfg.agent_name, "channel": context})
            result = saved(response)
        else:
            ref = bot_issues.run_reference(cfg, context, f"human:{ASKER}")
            if transport == "run-json":
                result = saved(client.post("/v1/bot-tools", json={"tool": name, "args": args, "reference": ref}))
            else:
                response = client.post("/v1/mcp/bot", headers={"Authorization": f"Bearer {ref}"},
                                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": name, "arguments": args}})
                assert response.status_code == 200, response.text
                mcp = response.json()["result"]
                result = {"ok": not mcp["isError"], "text": mcp["content"][0]["text"]}
        assert result["ok"] is True
        return result["text"]

    if transport == "network":
        opened = create_in_context(private.name)
        unlinked = create_in_context("unknown-room")
        expected = private.name
    else:
        opened = create_in_context("channel/general")
        unlinked = create_in_context(f"human:{ASKER}")
        expected = "general"

    for number, receipt in enumerate((opened, unlinked), 1):
        assert receipt == (
            f'Opened issue #{number} "Compare counts" on "Team issues", linked to this thread. '
            f"Say #{number} in your reply."
        )
    db.expire_all()
    links = db.execute(select(Issue.number, Channel.name).join(IssueThread, IssueThread.issue_id == Issue.id)
                       .join(Channel, Channel.id == IssueThread.channel_id)
                       .where(Issue.workspace_id == workspace["id"])).all()
    assert links == [(1, expected)]
    assert db.get(ChannelMember, (private.id, cfg.agent_name)) is None


def test_the_person_who_opened_an_issue_can_ask_the_bot_to_assign_it_to_them(
    client, db, workspace, sign_in
):
    sign_in(workspace, "member")
    cfg = _team(db, workspace)
    issue = Issue(workspace_id=workspace["id"], number=1, title="Check stock", created_by=f"human:{ASKER}")
    db.add(issue)
    db.commit()
    reference = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    result = saved(client.post("/v1/bot-tools", json={
        "reference": reference, "tool": "workspace_update_issue", "args": {"number": 1, "assignee": "asker"},
    }))
    assert result["ok"] is True and "given to" in result["text"]
    db.refresh(issue)
    assert issue.assignee == f"human:{ASKER}"


def test_an_asker_who_neither_opened_nor_holds_the_issue_cannot_take_it(
    client, db, workspace, sign_in
):
    sign_in(workspace, "member")
    cfg = _team(db, workspace)
    issue = Issue(workspace_id=workspace["id"], number=1, title="Check stock",
                  created_by="human:creator@issue.test", assignee="human:current@issue.test")
    db.add(issue)
    db.commit()

    reference = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    result = saved(client.post("/v1/bot-tools", json={
        "reference": reference, "tool": "workspace_update_issue", "args": {"number": 1, "assignee": "asker"},
    }))
    assert result == {
        "ok": False, "text": "Only whoever opened #1 or has it now may give it to someone else.",
    }
    db.refresh(issue)
    assert issue.assignee == "human:current@issue.test"
    assert db.scalars(select(IssueComment).where(IssueComment.issue_id == issue.id)).all() == []
    assert db.scalars(select(NotificationRecord).where(NotificationRecord.channel_name == f"issue:{issue.id}")).all() == []


def test_an_assignee_can_ask_the_bot_to_keep_the_assignment_without_writes(
    client, db, workspace, sign_in
):
    sign_in(workspace, "member")
    cfg = _team(db, workspace)
    issue = Issue(workspace_id=workspace["id"], number=1, title="Check stock",
                  created_by="human:creator@issue.test", assignee=f"human:{ASKER}")
    db.add(issue)
    db.commit()
    original = issue.updated_at
    reference = bot_issues.run_reference(cfg, "channel/general", f"human:{ASKER}")
    result = saved(client.post("/v1/bot-tools", json={
        "reference": reference, "tool": "workspace_update_issue", "args": {"number": 1, "assignee": "asker"},
    }))
    assert result == {"ok": True, "text": "#1 already is that way; nothing changed."}
    db.refresh(issue)
    assert (issue.assignee, issue.updated_at) == (f"human:{ASKER}", original)
    assert db.scalars(select(IssueComment).where(IssueComment.issue_id == issue.id)).all() == []
    assert db.scalars(select(NotificationRecord).where(NotificationRecord.channel_name == f"issue:{issue.id}")).all() == []
