"""Wire assertions against the application operations with memory ports."""

from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.boundary import issues as boundary
from app.business.issue_discussion import RESULT_NOT_FOUND, CommentReceipt, FileView, ParticipantFact
from app.business.access import Principal
from app.business.issues import (
    IssueAuthor, IssueFileFact, IssueKnowledgeFact, IssueLaneQuery, IssueListQuery,
    IssueOperations, IssueRejected, TEAM_BOARD,
)
from app.models import CloudAgentConfig, Node, User, Workspace, WorkspaceMember, WorkspaceMembership
from app.services import bot_issues
from tests.characterization_helpers import join_share_guest, machine, published_share, saved, share_token, sign_in  # noqa: F401
from tests.fakes.issues import (
    Board, Card, File, MemoryAttachments, MemoryBoards, MemoryBridges, MemoryIssues, MemoryRooms, MemorySignals,
    MemoryWork, issue_agents, issue_service, room,
)


@pytest.fixture
def issue_http(client, db, sign_in):
    token = "issue-boundary-device"
    workspace = Workspace(name="Issues wire", require_login=True, password_hash=token)
    db.add(workspace)
    db.flush()
    network = str(workspace.id)
    db.commit()
    member = sign_in({"id": network}, "author")
    viewer = sign_in({"id": network}, "reader", "viewer")

    work, calls = MemoryWork(), []
    issues, boards = MemoryIssues(calls, work), MemoryBoards(calls)
    issue = issues.issues["card"] = Card("card", 1, None, created_by="human:author@issue.test",
                                        created_by_name="Author", labels=["Release"])
    board = boards.boards["board"] = Board("board", "Shipping", issue.created_by)
    rooms, bridges = MemoryRooms(calls), MemoryBridges(calls)
    issues.members["author@issue.test"] = SimpleNamespace(email="author@issue.test", display_name="Author")
    issues.room_catalog.update({name: room(name) for name in ("general", "shipping-room", "owner-only")})
    issues.room_catalog["shipping-room"].id = "shipping-room-id"
    attachments = MemoryAttachments()
    discussion, _, _ = issue_service(issues=issues)
    # The signed member and viewer can read every seeded room.
    discussion.room_access.viewable_rooms.update(
        (Principal("human", email=f"{name}@issue.test", role=role), room_name)
        for name, role in (("author", "member"), ("reader", "viewer"))
        for room_name in ("general", "shipping-room", "owner-only")
    )
    operations = IssueOperations(work, issues, boards, MemorySignals(work), attachments,
                                 rooms, bridges, discussion.room_access, bridges, bridges, issue_agents(issues))
    discussion.attachments = MemoryAttachments()
    discussion.access.participants[("human", "new@example.net")] = ParticipantFact("New")
    discussion.access.participants[("agent", "agent-alpha")] = ParticipantFact("Alpha")
    original = boundary._operations, boundary._discussion, boundary._open_scope
    boundary.bind_issues(operations, discussion, lambda *_: nullcontext())

    def request(method, path="", *, body=None, headers=member, **query):
        return client.request(method, f"/v1/issues{path}", params={"network": network, **query},
                              headers=headers, json=body)

    try:
        yield SimpleNamespace(request=request, network=network, member=member, viewer=viewer, machine={"X-Workspace-Token": token}, issues=issues,
                              issue=issue, board=board, boards=boards, work=work, discussion=discussion,
                              attachments=attachments, operations=operations)
    finally:
        boundary.bind_issues(*original)


def test_list_issue_query_and_response(issue_http):
    card = issue_http.issue
    card.title, card.assignee = "100%_ready", card.created_by
    card.due_date = card.created_at.date()
    cards = [
        Card("other", 2, None, title=card.title, assignee="human:peer@issue.test", kanban_position=10),
        Card("false-match", 3, None, title="100XYready", assignee=card.assignee),
        Card("second", 4, None, title=card.title, assignee=card.assignee, status="in_progress"),
        Card("paused", 5, None, title=card.title, assignee=card.assignee, status="paused"),
        Card("closed", 6, None, title=card.title, assignee=card.assignee, status="closed"),
        Card("agent", 7, None, title=card.title, assignee="openagents:agent-alpha"),
        Card("unassigned", 8, None, title=card.title),
        Card("open-next", 9, None, title=card.title, assignee=card.assignee, kanban_position=20),
        Card("custom", 10, issue_http.board.id, title=card.title, assignee=card.assignee),
    ]
    issue_http.issues.issues.update({row.id: row for row in cards})
    request = issue_http.request
    params = {"q": "  %_ ", "assigned_to_me": "true", "active_only": "true"}
    result = saved(request("GET", **params, kanban="true", board=TEAM_BOARD, per_column="true", offset=0, limit=1))
    query, board_id = issue_http.issues.last_query
    assert isinstance(query, IssueLaneQuery)
    assert (query.offset, query.limit, query.filters.board, board_id) == (0, 1, "team", None)
    assert (query.filters.text, query.filters.assignees, query.filters.active) == (
        "%_", ("human:author@issue.test",), True,
    )
    assert [row["id"] for row in result["issues"]] == ["second", "card"]
    row = result["issues"][1]
    assert (row["number"], row["can_drag"], row["can_delete"]) == (1, True, True)
    assert row["due_date"] == card.due_date.isoformat()
    assert (result["next_offset"], result["next_in_column"]) == (1, {"open": "open-next"})
    continuation = saved(request("GET", **params, kanban="true", board=TEAM_BOARD, per_column="true",
                                 offset=result["next_offset"], limit=1))
    assert [row["id"] for row in continuation["issues"]] == ["open-next"]
    assert (continuation["next_offset"], continuation["next_in_column"]) == (None, {})
    records = issue_http.issues.issues
    records["open-next"].updated_at = card.updated_at + timedelta(seconds=1)
    flat_params = {**params, "board": TEAM_BOARD, "status": "open", "limit": 1}
    first = saved(request("GET", **flat_params))
    assert [row["id"] for row in first["issues"]] == ["open-next"]
    assert first["next_offset"] == 1 and "next_in_column" not in first
    second = saved(request("GET", **flat_params, offset=first["next_offset"]))
    assert [row["id"] for row in second["issues"]] == ["card"]
    assert second["next_offset"] is None and "next_in_column" not in second
    for values, expected in (
        ({"assigned_to_me": "true"}, {"card", "false-match", "second", "paused", "closed", "open-next", "custom"}),
        ({"assignee": " HUMAN:PEER@ISSUE.TEST "}, {"other"}),
        ({"assigned_to_me": "true", "assignee": "human:peer@issue.test"}, set()),
        ({"assignee": "openagents:AGENT-ALPHA"}, {"agent"}),
        ({"assignee": "none"}, {"unassigned"}),
        ({"status": "closed", "active_only": "true"}, {"closed"}),
        ({"status": "paused", "active_only": "true"}, {"paused"}),
    ):
        assert {row["id"] for row in saved(request("GET", **values))["issues"]} == expected

    for age, row in enumerate((card, records["second"], records["paused"], records["closed"])):
        row.title = f"Follow-up {row.status}"
        row.updated_at = card.updated_at + timedelta(seconds=age)
    active_params = {"q": "Follow-up", "assigned_to_me": "true", "active_only": "true", "limit": 1}
    first = saved(request("GET", **active_params))
    assert [row["id"] for row in first["issues"]] == ["second"]
    assert first["next_offset"] == 1 and "next_in_column" not in first
    second = saved(request("GET", **active_params, offset=first["next_offset"]))
    assert [row["id"] for row in second["issues"]] == ["card"]
    assert second["next_offset"] is None and "next_in_column" not in second


@pytest.mark.parametrize("params, query_type", [
    pytest.param({}, IssueListQuery, id="plain-default"),
    pytest.param({"kanban": "true", "per_column": "true", "board": TEAM_BOARD}, IssueLaneQuery, id="kanban-default"),
    pytest.param({"limit": 0}, None, id="below-minimum"),
    pytest.param({"limit": 201}, None, id="above-maximum"),
])
def test_issue_list_limit_defaults_and_bounds(issue_http, params, query_type):
    issues = issue_http.issues
    with patch.object(issues, "list_details", wraps=issues.list_details) as list_details:
        response = issue_http.request("GET", **params)

    if query_type is None:
        assert response.status_code == 422, response.text
        assert issues.last_query is None
        list_details.assert_not_called()
    else:
        assert response.status_code == 200, response.text
        query, _ = issues.last_query
        assert isinstance(query, query_type)
        assert query.limit == 100


def test_issue_list_rejects_unbound_column_pagination_and_an_unknown_board(issue_http):
    unbound = issue_http.request("GET", per_column="true")
    assert (unbound.status_code, unbound.json()["detail"]) == (422, "Column pagination requires a Kanban board")
    missing_board = issue_http.request("GET", kanban="true", per_column="true")
    assert (missing_board.status_code, missing_board.json()) == (
        422, {"detail": "Column pagination requires a Kanban board"},
    )
    unknown = issue_http.request("GET", board="missing")
    assert (unknown.status_code, unknown.json()["detail"]) == (404, "Issue board not found")


def test_issue_list_denies_missing_credentials_and_allows_viewer_reads(issue_http):
    denied = issue_http.request("GET", headers={})
    assert (denied.status_code, denied.json()["detail"]) == (403, "You do not have access to this action in this workspace")
    rows = issue_http.issues.issues
    rows["legacy"] = Card("legacy", None, None)
    rows["custom"] = Card("custom", 2, issue_http.board.id)
    rows["ranked"] = Card("ranked", 3, None, kanban_position=1)
    page = saved(issue_http.request("GET", headers=issue_http.viewer | issue_http.machine, kanban="true"))
    assert [row["id"] for row in page["issues"]] == ["custom", "card", "legacy", "ranked"]
    assert page["issues"][2]["number"] is None
    assert all(not row["can_drag"] and not row["can_delete"] for row in page["issues"])
    assert saved(issue_http.request("GET", headers=issue_http.viewer))["issues"]
    assert saved(issue_http.request("GET", "/1", headers=issue_http.viewer))["can_delete"] is False
    page = saved(issue_http.request("GET", headers=issue_http.machine, kanban="true"))
    assert page["issues"][0]["can_drag"] is True and page["issues"][0]["can_delete"] is False
    sign_in = issue_http.request("GET", headers=issue_http.machine, assigned_to_me="true")
    assert (sign_in.status_code, sign_in.json()["detail"]) == (401, "Sign in to view issues assigned to you")


def test_workspace_issue_routes_refuse_jam_guests_and_room_scoped_devices(issue_http, client, db, sign_in):
    """Room credentials stay scoped while a workspace device can read and comment."""
    jam = published_share(client)
    workspace = {"id": jam["workspaceId"], "token": jam["token"]}
    params = {"network": workspace["id"]}
    source = "openagents:pr-reviewer"
    issue = saved(client.post("/v1/issues", params=params, headers=machine(workspace),
                              json={"source": source, "title": "Inspect checkout"}))
    token = share_token(jam)
    guest = join_share_guest(client, token)
    guest_headers = {"X-Guest-Session": guest["session"]}
    assert client.get(f"/v1/guest-links/public/{token}", headers=guest_headers).status_code == 200
    db.add_all([
        Node(workspace_id=workspace["id"], node_key="guest-device", token="scoped-device-token",
             scope_channel=jam["channel"]["name"], scope_agent="pr-reviewer"),
        Node(workspace_id=workspace["id"], node_key="member-device", token="unscoped-device-token"),
    ])
    outsider = sign_in(workspace, "outsider")
    user = db.scalar(select(User).where(User.email == "outsider@issue.test"))
    db.execute(delete(WorkspaceMembership).where(WorkspaceMembership.user_id == user.id))
    db.commit()

    numbered = f"/v1/issues/{issue['number']}"
    comments = f"/v1/issues/{issue['id']}/comments"
    for headers in ({}, outsider | machine(workspace), guest_headers, {"X-Workspace-Token": "scoped-device-token"}):
        for route in ("/v1/issues", numbered, "/v1/issues/boards", "/v1/issues/labels", "/v1/issues/board-version"):
            assert client.get(route, params={**params, "board": "team"}, headers=headers).status_code == 403, route
        assert client.post(comments, params=params, headers=headers, json={"content": "No issue access"}).status_code == 403

    headers = {"X-Workspace-Token": "unscoped-device-token"}
    assert saved(client.get(numbered, params=params, headers=headers))["created_by"] == source
    assert saved(client.post(comments, params=params, headers=headers,
                             json={"content": "Allowed machine", "source": source}))["author"] == source


def test_issue_board_list_version_and_labels_wire(issue_http, sign_in):
    card, board, records = issue_http.issue, issue_http.board, issue_http.issues
    records.issues.clear()
    issue_http.boards.boards.clear()
    team = {"id": "team", "name": "Team issues", "default": True, "active_count": 0, "can_manage": False}
    assert saved(issue_http.request("GET", "/boards"))["boards"] == [team]
    records.issues[card.id] = card
    records.issues["shipping-card"] = Card("shipping-card", 2, board.id)
    records.issues["team-second"] = Card("team-second", 3, None, updated_at=card.updated_at - timedelta(seconds=1))
    issue_http.boards.boards[board.id] = board
    admin = sign_in({"id": issue_http.network}, "other-admin", "admin")
    for headers, manages in ((issue_http.member, True), (admin, True), (issue_http.machine, False),
                             (issue_http.viewer | issue_http.machine, False)):
        assert saved(issue_http.request("GET", "/boards", headers=headers))["boards"] == [
            {**team, "active_count": 2},
            {"id": "board", "name": "Shipping", "default": False, "active_count": 1,
             "created_by": card.created_by, "can_manage": manages},
        ]
        assert saved(issue_http.request("GET", "/labels", headers=headers)) == {"labels": ["Release"]}
        detail = saved(issue_http.request("GET", "/1", headers=headers))
        assert (detail["id"], detail["can_delete"]) == ("card", manages)
        assert saved(issue_http.request("GET", "/board-version", headers=headers, board="team")) == {
            "version": f"2/{card.updated_at.isoformat()}",
        }
    assert issue_http.request("GET", "/labels", headers={"X-Workspace-Token": "invalid"}).status_code == 403


def test_issue_creation_uses_signed_author_and_serializes_the_new_card(issue_http):
    issue_http.issues.members["ben@issue.test"] = SimpleNamespace(email="ben@issue.test", display_name="Ben")
    card = saved(issue_http.request("POST", body={"title": "  New issue ", "description": " Notes ",
                                                 "source": "openagents:spoofed", "board_id": "board",
                                                 "assignee": "human:ben@issue.test"}))
    assert (card["number"], card["title"], card["description"], card["created_by"], card["board_id"]) == (
        2, "New issue", "Notes", "human:author@issue.test", "board",
    )
    assert (card["created_by_name"], card["assignee"], card["assignee_name"]) == ("Author", "human:ben@issue.test", "Ben")
    assert issue_http.work.committed == 1


def test_issue_creation_validation_and_unknown_board_wire(issue_http):
    for payload in ({}, {"title": " "}, {"title": "x" * 241}):
        refused = issue_http.request("POST", body=payload)
        assert refused.status_code == 422
    unknown = issue_http.request("POST", body={"title": "Task", "board_id": "missing"})
    assert (unknown.status_code, unknown.json()["detail"]) == (404, "Issue board not found")
    unavailable = issue_http.request("POST", body={"title": "Task", "channel_name": "foreign-room"})
    assert (unavailable.status_code, unavailable.json()["detail"]) == (404, "Thread not found")
    assert "agent-alpha" in issue_http.issues.agents
    assert issue_http.request("POST", body={"title": "Task", "assignee": "openagents:agent-alpha"}).status_code == 422
    assert issue_http.work.committed == 0


def test_signed_issue_attachments_use_the_callers_reader_and_empty_patch_removes_files(issue_http, sign_in):
    ann = sign_in({"id": issue_http.network}, "ann")
    reader = ("human", "ann@issue.test", "member")
    private = IssueFileFact(File("private", "private"), True, False)
    knowledge = IssueKnowledgeFact("restricted", True, False)
    for attachments in (issue_http.attachments, issue_http.discussion.attachments):
        attachments.records["private"] = private
        attachments.entries["restricted"] = knowledge
    for path, fields, detail in (
        ("", {"title": "New", "file_ids": ["private"]}, "Selected file is unavailable"),
        ("", {"title": "New", "knowledge_ids": ["restricted"]}, "Selected knowledge is unavailable"),
        ("/card/comments", {"content": "Read this", "file_ids": ["private"]}, "Selected file is unavailable"),
        ("/card/comments", {"content": "@agent-alpha read this", "knowledge_ids": ["restricted"]},
         "Selected knowledge is unavailable"),
    ):
        denied = issue_http.request("POST", path, headers=ann | issue_http.machine, body=fields)
        assert (denied.status_code, denied.json()) == (404, {"detail": detail})
    for attachments in (issue_http.attachments, issue_http.discussion.attachments):
        assert attachments.checked and {(fact.kind, fact.email, fact.role) for _, fact in attachments.checked} == {reader}
        assert attachments.promoted == []
    assert issue_http.work.committed == 0
    assert list(issue_http.issues.issues) == ["card"] and issue_http.issues.comments["card"] == []
    assert issue_http.discussion.rooms.posts == []

    issue_http.issue.knowledge_ids = ["restricted"]
    issue_http.issue.file_ids = ["private"]
    issue_http.attachments.checked.clear()
    edited = saved(issue_http.request("PATCH", "/card", headers=ann, body={"file_ids": []}))
    assert (edited["file_ids"], edited["knowledge_ids"]) == ([], ["restricted"])
    assert issue_http.attachments.checked == []


def test_signed_board_management_uses_the_peers_actual_role(issue_http, sign_in):
    ws = {"id": issue_http.network}
    peer, admin = sign_in(ws, "peer"), sign_in(ws, "admin", "admin")
    created = saved(issue_http.request("POST", "/boards", body={"name": "Product"}))
    board_id = created["id"]
    assert created == {"id": board_id, "name": "Product", "default": False, "active_count": 0,
                       "created_by": "human:author@issue.test", "can_manage": True}
    denied = issue_http.request("PATCH", f"/boards/{board_id}", headers=peer, body={"name": "Peer edit"})
    assert (denied.status_code, denied.json()) == (
        403, {"detail": "Only the person who created this board or a workspace admin can change it"},
    )
    assert issue_http.boards.boards[board_id].name == "Product"
    issue_http.issue.board_id = board_id
    assert saved(issue_http.request("DELETE", f"/boards/{board_id}", headers=admin)) == {
        "id": board_id, "deleted": True, "moved_issues": 1,
    }
    moved = saved(issue_http.request("GET", "/1"))
    assert moved["board_id"] == "team" and moved["number"] == 1 and issue_http.issue.board_id is None


def test_issue_lists_keep_signed_assignee_named_lane_and_machine_label_projections(issue_http, sign_in):
    peer = sign_in({"id": issue_http.network}, "peer")
    rows = issue_http.issues.issues
    card = issue_http.issue
    card.assignee, card.labels, card.board_id = card.created_by, ["API", "Bug"], "board"
    rows["peer"] = Card("peer", 2, "board", assignee="human:peer@issue.test", labels=["api", "ๆๅ"])
    rows["team"] = Card("team", 3, None, assignee="human:team@issue.test")
    for credentials, issue_id in ((issue_http.member, "card"), (peer, "peer")):
        page = saved(issue_http.request("GET", headers=credentials, assigned_to_me="true"))
        assert [row["id"] for row in page["issues"]] == [issue_id]
        assert page["next_offset"] is None
    page = saved(issue_http.request("GET", board=issue_http.board.id, kanban="true", per_column="true", limit=1))
    query, board_id = issue_http.issues.last_query
    assert isinstance(query, IssueLaneQuery) and (query.filters.board, board_id) == ("board", "board")
    assert [row["id"] for row in page["issues"]] == ["peer"]
    assert (page["next_offset"], page["next_in_column"]) == (1, {"open": "card"})
    assert saved(issue_http.request("GET", "/labels", headers=issue_http.machine)) == {"labels": ["API", "Bug", "ๆๅ"]}


def test_issue_detail_keeps_ordinary_comments_for_machine_and_viewer_with_token(issue_http):
    expected = (
        ("human:ann", "Ann", "Ordinary discussion"),
        ("openagents:agent-alpha", "Alpha", "Ordinary agent comment"),
    )
    for source, name, content in expected:
        saved(issue_http.request("POST", "/card/comments", headers=issue_http.machine,
                                 body={"source": source, "source_name": name, "content": content}))
    for headers in (issue_http.machine, issue_http.viewer | issue_http.machine):
        readback = saved(issue_http.request("GET", "/card", headers=headers))
        assert [(row["author"], row["author_name"], row["content"]) for row in readback["comments"]] == list(expected)


def test_issue_status_wire_accepts_signed_moves_and_patch_to_verifying(issue_http):
    for status in ("in_progress", "paused", "verifying", "closed", "open"):
        assert saved(issue_http.request("POST", "/card/move", body={"board": "team", "status": status}))["status"] == status
    assert saved(issue_http.request("PATCH", "/card", body={"status": "verifying"}))["status"] == "verifying"
    for query in ({"status": "verifying"}, {"active_only": "true"}):
        page = saved(issue_http.request("GET", **query))
        assert [(row["id"], row["status"]) for row in page["issues"]] == [("card", "verifying")]


def test_create_rename_delete_board_wire(issue_http):
    created = saved(issue_http.request("POST", "/boards", body={"name": " Product   reports "}))
    board_id = created["id"]
    assert (created["name"], created["active_count"], created["can_manage"]) == ("Product reports", 0, True)
    assert saved(issue_http.request("PATCH", f"/boards/{board_id}", body={"name": "Archive"})) == {
        "id": board_id, "name": "Archive",
    }
    issue_http.issue.board_id = board_id
    issue_http.issues.issues["second"] = Card("second", 2, board_id, title="Second")
    assert saved(issue_http.request("DELETE", f"/boards/{board_id}")) == {
        "id": board_id, "deleted": True, "moved_issues": 2,
    }
    assert issue_http.issue.board_id is None


def test_issue_board_mutation_maps_conflict_validation_and_missing(issue_http, sign_in):
    machine = issue_http.request("POST", "/boards", body={"name": "No machine board"}, headers=issue_http.machine)
    assert (machine.status_code, machine.json()["detail"]) == (403, "Sign in to create an issue board")
    conflict = issue_http.request("POST", "/boards", body={"name": "shipping"})
    assert (conflict.status_code, conflict.json()["detail"]) == (409, "A board with this name already exists")
    assert issue_http.request("POST", "/boards", body={"name": "   "}).status_code == 422
    missing = issue_http.request("DELETE", "/boards/team")
    assert (missing.status_code, missing.json()["detail"]) == (404, "Issue board not found")
    admin = sign_in({"id": issue_http.network}, "board-admin", "admin")
    renamed = saved(issue_http.request("PATCH", "/boards/board", body={"name": "Archive"}, headers=admin))
    assert renamed == {"id": "board", "name": "Archive"}
    denied = issue_http.request("DELETE", "/boards/board", headers=issue_http.machine)
    assert denied.status_code == 403


def test_issue_detail_number_and_patch_wire(issue_http):
    for path in ("/1", "/card"):
        detail = saved(issue_http.request("GET", path))
        assert detail["id"] == "card" and detail["comments"] == [] and detail["threads"] == []
        assert "tasks" not in detail
    machine_origin = {"source": "human:calendar-agent", "source_name": "Calendar worker"}
    for status in ("in_progress", "closed"):
        assert saved(issue_http.request("PATCH", "/1", headers=issue_http.machine,
                                        body={**machine_origin, "status": status}))["status"] == status
    result = saved(issue_http.request("PATCH", "/1", body={"due_date": "2026-12-08",
                                                         "labels": [" Release ", "release", " QA "]}))
    assert (result["id"], result["status"], result["due_date"], result["labels"]) == (
        "card", "closed", "2026-12-08", ["Release", "QA"],
    )
    assert saved(issue_http.request("PATCH", "/1", body={"due_date": "2026-01-01"}))["due_date"] == "2026-01-01"
    assert saved(issue_http.request("GET", headers=issue_http.viewer))["issues"][0]["due_date"] == "2026-01-01"
    assert saved(issue_http.request("PATCH", "/1", body={"due_date": None}))["due_date"] is None
    for board in ("board", "team"):
        assert saved(issue_http.request("PATCH", "/1", body={"board_id": board}))["board_id"] == board
    assert saved(issue_http.request("PATCH", "/1", headers=issue_http.machine,
                                    body={**machine_origin, "status": "open"}))["status"] == "open"
    detail = saved(issue_http.request("GET", "/card", headers=issue_http.machine))
    assert detail["status"] == "open"
    comments = detail["comments"]
    assert [(note["content"], note["author"], note["author_name"]) for note in comments if note["kind"] == "status"] == [
        (transition, "human:calendar-agent", "Calendar worker")
        for transition in ("open → in_progress", "in_progress → closed", "closed → open")
    ]
    assert [note["content"] for note in comments if note["kind"] == "activity" and note["content"].startswith("moved ")] == [
        "moved this issue to Shipping", "moved this issue to Team issues",
    ]


def test_issue_patch_accepts_status_and_due_date_together_and_lists_the_date(issue_http):
    result = issue_http.request("PATCH", "/card", body={"status": "closed", "due_date": "2026-01-01"})
    assert result.status_code == 200
    (card,) = saved(issue_http.request("GET", headers=issue_http.viewer))["issues"]
    assert card["due_date"] == "2026-01-01"


def test_issue_read_and_update_map_missing_and_invalid_inputs(issue_http):
    assert issue_http.request("GET", "/2").status_code == 404
    change = issue_http.request("PATCH", "/unknown", body={"title": "Renamed"})
    assert (change.status_code, change.json()["detail"]) == (404, "Issue not found")
    fields_to_refuse = [{"status": "invalid"}, {"status": "checking"}, {"title": " "}, {"labels": [" "]},
                        {"assignee": "openagents:agent-alpha"}]
    fields_to_refuse += [{"due_date": value} for value in (
        "2026-02-29", "2026-13-01", "2026-1-01", "2026-01-01T00:00:00Z", "", 1792895521, True,
    )]
    for fields in fields_to_refuse:
        assert issue_http.request("PATCH", "/card", body=fields).status_code == 422
    assert saved(issue_http.request("GET", "/card"))["due_date"] is None


def test_signed_admin_or_owner_can_change_due_date_and_assignee_on_a_bot_issue(issue_http, sign_in):
    workspace = {"id": issue_http.network}
    admin = sign_in(workspace, "admin", "admin")
    owner = sign_in(workspace, "owner", "owner")
    issue_http.issue.created_by = "openagents:agent-alpha"
    payload = {"source": issue_http.issue.created_by, "source_name": "Agent Alpha"}
    assert issue_http.issue.assignee is None
    due_date_refusal = {"detail": "Only the person who opened this issue or a workspace admin can change its due date"}
    machine = issue_http.request("PATCH", "/card", headers=issue_http.machine,
                                 body={"source": issue_http.issue.created_by, "due_date": "2028-02-29"})
    assert (machine.status_code, machine.json()) == (403, due_date_refusal)
    expected_history = []
    for name, signed in (("admin", admin), ("owner", owner)):
        claimed = f"human:{name}@issue.test"
        for body, refusal in (
            ({"due_date": "2028-02-29"}, due_date_refusal),
            ({"assignee": "human:author@issue.test"},
             {"detail": "You do not have permission to reassign this issue"}),
        ):
            denied = issue_http.request("PATCH", "/card", headers=issue_http.member, body={**body, "source": claimed})
            assert (denied.status_code, denied.json()) == (403, refusal)
        assert (issue_http.issue.due_date, issue_http.issue.assignee) == (None, None)

        for field, value, kind, content in (
            ("due_date", "2028-02-29", "due_date", "2028-02-29"),
            ("assignee", "human:author@issue.test", "activity", "assigned this issue to Author"),
            ("due_date", None, "due_date", ""),
            ("assignee", None, "activity", "removed the assignment"),
        ):
            changed = saved(issue_http.request("PATCH", "/card", headers=signed | issue_http.machine,
                                                body={**payload, field: value}))
            assert changed[field] == saved(issue_http.request("GET", "/card"))[field] == value
            if field == "assignee":
                assert changed["assignee_name"] == ("Author" if value else None)
            expected_history.append((kind, content, claimed, name.title()))
    history = saved(issue_http.request("GET", "/card"))["comments"]
    assert sorted((row["kind"], row["content"], row["author"], row["author_name"]) for row in history) == sorted(expected_history)


def test_issue_move_and_delete_wire(issue_http):
    conflict = issue_http.request("POST", "/card/move", body={"board": "board", "status": "verifying"})
    assert (conflict.status_code, conflict.json()["detail"]) == (409, "The issue has moved to another board")
    rows = issue_http.issues.issues
    rows["anchor"] = Card("anchor", 2, None, "verifying", 1024)
    rows["foreign"] = Card("foreign", 3, "board", "verifying", 2048)
    bad_anchor = issue_http.request("POST", "/card/move", body={"board": "team", "status": "verifying", "before": "foreign"})
    assert (bad_anchor.status_code, bad_anchor.json()["detail"]) == (409, "The destination card is no longer in this column")
    assert issue_http.issue.status == "open"
    moved = saved(issue_http.request("POST", "/card/move", body={"board": "team", "status": "verifying", "before": "anchor"}))
    assert (moved["id"], moved["status"]) == ("card", "verifying")
    lane = saved(issue_http.request("GET", board="team", kanban="true", per_column="true"))
    assert [card["id"] for card in lane["issues"]] == ["card", "anchor"]
    assert issue_http.request("DELETE", "/card", headers=issue_http.machine).status_code == 403
    assert saved(issue_http.request("DELETE", "/card")) == {"id": "card", "deleted": True}
    assert set(issue_http.issues.issues) == {"anchor", "foreign"}


def test_issue_discussion_comment_link_and_roster_wire(issue_http, sign_in):
    request = issue_http.request
    assert request("POST", "/card/comments", body={"content": " "}).status_code == 422
    assert request("POST", "/card/comments", body={"content": "see", "file_ids": [f"f{i}" for i in range(21)]}).status_code == 422
    assert request("POST", "/unknown/comments", body={"content": "no"}).status_code == 404
    attachment = {"file_id": "shot", "filename": "shot.png", "content_type": "image/png", "size": 3}
    issue_http.discussion.access.readable_files["shot"] = FileView(**attachment)
    issue_http.discussion.attachments.records["shot"] = IssueFileFact(File("shot", "public"), True, True)
    comment = saved(request("POST", "/card/comments", body={"content": "", "file_ids": ["shot"]}))
    assert comment == {
        "id": issue_http.issues.comments["card"][0].id, "content": "", "author": "human:author@issue.test",
        "author_name": "Author", "kind": "comment", "source_event_id": None,
        "file_ids": ["shot"], "created_at": comment["created_at"],
    }
    assert comment["created_at"].endswith("+00:00")
    missing = request("POST", "/card/comments", body={"content": "See this", "file_ids": ["missing"]})
    assert (missing.status_code, missing.json()["detail"]) == (404, "Selected file is unavailable")
    issue_http.discussion.attachments.records["bens"] = IssueFileFact(File("bens", "private"), True, False)
    unreadable = request("POST", "/card/comments", body={"content": "see", "file_ids": ["bens"]})
    assert (unreadable.status_code, unreadable.json()) == (404, {"detail": "Selected file is unavailable"})
    assert len(issue_http.issues.comments["card"]) == 1
    assert request("POST", "/card/links", body={"channel_name": "unseeded"}).status_code == 404
    foreign = room("foreign-room", workspace_id="elsewhere")
    issue_http.issues.room_catalog[foreign.id] = foreign
    issue_http.issues.room_links["card"].append(foreign)
    assert request("POST", "/card/links", body={"channel_name": foreign.name}).status_code == 404
    assert saved(request("POST", "/card/links", body={"channel_name": "shipping-room"})) == {"linked": True}
    ben = sign_in({"id": issue_http.network}, "ben")
    issue_http.discussion.room_access.viewable_rooms.add(
        (Principal("human", email="ben@issue.test", role="member"), "shipping-room"))
    participants = [{"kind": "human", "id": "new@example.net"}, {"kind": "agent", "id": "agent-alpha"}]
    for _ in range(2):
        assert request("POST", "/card/participants", headers=ben, body={"participants": participants}).status_code == 200
    detail = saved(request("GET", "/card", headers=ben))
    assert [linked["channel_name"] for linked in detail["threads"]] == ["shipping-room"]
    (note,) = [item for item in detail["comments"] if item.get("id") == comment["id"]]
    assert (note["file_ids"], note["attachments"]) == (["shot"], [attachment])
    roster = sorted((person["source"], person["name"]) for person in detail["participants"])
    assert roster == [("human:author@issue.test", "Author"), ("human:new@example.net", "New"), ("openagents:agent-alpha", "Alpha")]
    assert saved(request("POST", "/card/participants/remove", body={"kind": "agent", "id": "agent-alpha"})) == {"removed": True}
    assert saved(request("PATCH", "/card/my-agent-sharing", body={"mode": "approval"})) == {"mode": "approval"}
    assert issue_http.work.committed == 6


def test_issue_read_merges_approval_cards_into_the_discussion_by_time_then_id(issue_http):
    """The issue read adds each linked-room approval as a card and orders the discussion by time, then id."""
    work = issue_http.issues.room_catalog["shipping-room"]
    issue_http.issues.room_links["card"].append(work)
    saved(issue_http.request("POST", "/card/comments", body={"content": "My note"}))
    note = issue_http.issues.comments["card"][0]
    card = {"id": "c-approval", "status": "pending"}
    issue_http.discussion.approvals.approval_rows["shipping-room"] = [
        SimpleNamespace(id="~approval", action="Review", created_at=note.created_at, approval=card)]

    comments = saved(issue_http.request("GET", "/card"))["comments"]

    assert [(item["id"], item["kind"]) for item in comments] == [
        ("reply-shipping-room-id", "result"), (note.id, "comment"), ("~approval", "approval")]
    assert comments[-1] == {"id": "~approval", "author": "system:approval", "author_name": "Approval",
                            "kind": "approval", "content": "Review", "source_event_id": None,
                            "created_at": note.created_at.isoformat(), "approval": card}


def test_empty_source_event_reaches_the_comment_write_unchanged(issue_http, client):
    """An explicit empty source event follows the ordinary append and surfaces its failure."""
    comment = issue_http.discussion.comment

    def append(key, author, reader, draft):
        if draft.source_event_id == "":
            raise RuntimeError("The comment foreign key rejected the empty event")
        return comment(key, author, reader, draft)

    with patch.object(issue_http.discussion, "comment", side_effect=append):
        result = TestClient(client.app, raise_server_exceptions=False).post(
            "/v1/issues/card/comments", params={"network": issue_http.network}, headers=issue_http.machine,
            json={"content": "A plain comment", "source_event_id": ""},
        )

    assert result.status_code == 500
    assert issue_http.issues.comments["card"] == []


@pytest.mark.parametrize("route, body", [
    ("tasks", {"title": "Old issue task"}),
    ("threads", {"agents": ["agent-alpha"], "instruction": "Legacy"}),
])
def test_removed_issue_work_routes_return_not_found(issue_http, route, body):
    assert issue_http.request("POST", f"/card/{route}", headers=issue_http.machine, body=body).status_code == 404


@pytest.mark.parametrize("method, suffix, body", [
    ("GET", "/card", None),
    ("PATCH", "/card", {"status": "closed"}),
    ("POST", "/card/comments", {"content": "no"}),
    ("POST", "/card/participants", {"participants": [{"kind": "agent", "id": "agent-alpha"}]}),
    ("POST", "", {"title": "Cross workspace", "channel_name": "general"}),
])
def test_issue_routes_enter_the_requested_workspace_scope(issue_http, client, db, method, suffix, body):
    other = Workspace(name="Other Issues", password_hash="other-issue-device")
    db.add(other)
    db.flush()
    network = str(other.id)
    db.commit()
    error = "Issue not found" if suffix else "Thread not found"

    def open_scope(_db, workspace):
        if str(workspace) == network:
            raise IssueRejected("missing", error)
        return nullcontext()

    with patch.object(boundary, "_open_scope", side_effect=open_scope) as scope:
        result = client.request(method, f"/v1/issues{suffix}", params={"network": network},
                                headers={"X-Workspace-Token": "other-issue-device"}, json=body)

    assert (result.status_code, result.json()) == (404, {"detail": error})
    assert str(scope.call_args.args[1]) == network


@pytest.mark.parametrize("reason, status, message", [
    ("missing", 404, RESULT_NOT_FOUND),
    ("conflict", 409, "This thread cannot receive replies"),
    ("invalid", 422, "Only human comments can reply to agent work"),
])
def test_issue_reply_refusals_keep_the_wire_status_and_body(issue_http, reason, status, message):
    with patch.object(issue_http.discussion, "comment", side_effect=IssueRejected(reason, message)):
        result = issue_http.request("POST", "/card/comments", headers=issue_http.machine,
                                    body={"content": "@agent-alpha hi", "reply_to_event_id": "answer",
                                          "source": "openagents:agent-alpha" if reason == "invalid" else "human:alice"})
    assert (result.status_code, result.json()) == (status, {"detail": message})


def test_issue_roster_wire_refuses_a_group_without_any_participant_write(issue_http):
    with patch.object(issue_http.discussion, "add_participants",
                      wraps=issue_http.discussion.add_participants) as add:
        result = issue_http.request("POST", "/card/participants", body={"participants": [
            {"kind": "human", "id": "new@example.net"}, {"kind": "group", "id": "all"},
        ]})
    assert result.status_code == 422
    add.assert_not_called()
    assert issue_http.issues.saved_rosters == []


def test_issue_work_comment_returns_the_linked_room(issue_http):
    """One successful comment can return a work room and a warning about another agent."""
    content = "@agent-alpha and @agent-beta Please investigate"
    warning = ("Your comment was posted, but agent-beta wasn’t asked to work. "
               "Ask Beta owner to enable sharing or require approval in this issue’s Details.")
    receipt = CommentReceipt({"id": "comment", "content": content}, channel="issue-work-existing", dispatch_error=warning)
    with patch.object(issue_http.discussion, "comment", return_value=receipt):
        response = issue_http.request("POST", "/card/comments", body={"content": content})

    assert saved(response) == {
        "id": "comment", "content": content, "channel_name": "issue-work-existing", "dispatch_error": warning,
    }


def test_machine_issue_writes_keep_the_supplied_author_name(issue_http):
    issue = saved(issue_http.request("POST", headers=issue_http.machine, body={
        "title": "A machine-created issue", "source": "human:alice", "source_name": "Alice",
    }))
    assert (issue["created_by"], issue["created_by_name"]) == ("human:alice", "Alice")
    data = saved(issue_http.request("POST", f"/{issue['id']}/comments", headers=issue_http.machine, body={
        "content": "Let's discuss", "source": "human:bob-id", "source_name": "Bob",
    }))
    assert (data["content"], data["author"], data["author_name"]) == ("Let's discuss", "human:bob-id", "Bob")
    assert issue_http.discussion.discussion.appended == [(IssueAuthor("human:bob-id", "Bob"), "Let's discuss", [], None)]
    detail = saved(issue_http.request("GET", f"/{issue['id']}", headers=issue_http.machine))
    assert detail["status"] == "open" and detail["threads"] == []
    assert [comment["id"] for comment in detail["comments"]] == [data["id"]]
    assert "tasks" not in detail


def test_issue_comment_wire_keeps_passive_mentions_and_maps_closed_work_conflict(issue_http):
    path = "/card/comments"
    origin = {"source": "human:alice", "content": "@agent-alpha investigate"}
    passive = saved(issue_http.request("POST", path, headers=issue_http.machine, body=origin))
    assert passive.get("channel_name") is None and passive.get("dispatch_error") is None
    saved(issue_http.request("POST", "/card/participants", headers=issue_http.machine,
                             body={"participants": [{"kind": "agent", "id": "agent-alpha"}]}))
    saved(issue_http.request("PATCH", "/card", headers=issue_http.machine,
                             body={"source": "human:alice", "status": "closed"}))
    refused = issue_http.request("POST", path, headers=issue_http.machine, body=origin)
    assert (refused.status_code, refused.json()) == (
        409, {"detail": "Reopen the issue before asking an agent to work"},
    )
    detail = saved(issue_http.request("GET", "/card", headers=issue_http.machine))
    assert [note["kind"] for note in detail["comments"] if note["kind"] in {"comment", "status"}] == [
        "comment", "status",
    ]
    assert detail["threads"] == []


def test_issue_roster_wire_uses_the_verified_adder_and_the_submitted_removal_id(issue_http, sign_in):
    request = issue_http.request
    ann = sign_in({"id": issue_http.network}, "ann")
    issue_http.issues.room_links["card"].append(room("shipping-room"))
    person = {"kind": "human", "id": "new@example.net"}
    agent = {"kind": "agent", "id": "agent-alpha"}
    with patch.object(issue_http.discussion, "add_participants", wraps=issue_http.discussion.add_participants) as add:
        for _ in range(2):
            roster = saved(request("POST", "/card/participants", headers=ann, body={"participants": [person]}))
            assert [item["source"] for item in roster["participants"]].count("human:new@example.net") == 1
        assert [call.args[1] for call in add.call_args_list] == [IssueAuthor("human:ann@issue.test", "Ann")] * 2
    assert saved(request("POST", "/card/participants/remove", headers=issue_http.machine, body=agent)) == {"removed": True}
    after = saved(request("GET", "/card"))
    assert {row["source"] for row in after["participants"]} == {"human:author@issue.test", "human:new@example.net"}
    assert [linked["channel_name"] for linked in after["threads"]] == ["shipping-room"]
    saved(request("POST", "/card/participants", body={"participants": [agent]}))
    restored = saved(request("GET", "/card"))
    assert "openagents:agent-alpha" in {row["source"] for row in restored["participants"]}


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "", {"title": "Try"}),
    ("POST", "/boards", {"name": "Try"}),
    ("PATCH", "/boards/board", {"name": "Try"}),
    ("DELETE", "/boards/board", None),
    ("PATCH", "/card", {"title": "Try"}),
    ("POST", "/card/move", {"board": "team", "status": "open"}),
    ("DELETE", "/card", None),
    ("POST", "/card/comments", {"content": "Try"}),
    ("POST", "/card/links", {"channel_name": "shipping-room"}),
    ("POST", "/card/participants", {"participants": [{"kind": "human", "id": "new@example.net"}]}),
    ("POST", "/card/participants/remove", {"kind": "agent", "id": "agent-alpha"}),
    ("PATCH", "/card/my-agent-sharing", {"mode": "yes"}),
])
def test_issue_writes_refuse_viewer_before_the_operations(issue_http, method, path, body):
    for credentials in (issue_http.viewer, issue_http.viewer | issue_http.machine):
        response = issue_http.request(method, path, body=body, headers=credentials)
        assert (response.status_code, response.json()) == (
            403, {"detail": "You do not have access to this action in this workspace"},
        )
    assert issue_http.work.opened == 0


@pytest.fixture
def bot_tool(client, db, issue_http):
    workspace_id = issue_http.network
    asker = "author@issue.test"
    config = CloudAgentConfig(workspace_id=workspace_id, agent_name="nok", provider="changbot", model="changbot", api_key="test")
    device = Node(workspace_id=workspace_id, node_key="issue-device", token="issue-device-token")
    db.add_all([config, device])
    db.flush()
    db.add_all([
        WorkspaceMember(workspace_id=workspace_id, agent_name="nok", owner_email=asker, status="online", node_id=device.id),
        WorkspaceMember(workspace_id=workspace_id, agent_name="other", status="online"),
    ])
    db.commit()
    issue_http.issues.members[asker] = SimpleNamespace(email=asker, display_name="Author")
    issue_http.issues.agents["nok"] = SimpleNamespace(agent_name="nok", owner_email=asker, status="online", display_name="นก")

    def call(transport, name, args, credential=True, context="channel/general", shared=False, *, raw=False,
             has_requester=True):
        reference = bot_issues.run_reference(config, context, f"human:{asker}" if has_requester else "")
        if transport == "mcp":
            response = client.post("/v1/mcp/bot", headers={"Authorization": f"Bearer {reference}"} if credential else {},
                                   json={"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                         "params": {"name": name, "arguments": args}})
            assert response.status_code == 200, response.text
            wire = response.json()
            assert (wire["jsonrpc"], wire["id"]) == ("2.0", 7)
            result = wire["result"]
            if raw:
                return result
            return not result["isError"], result["content"][0]["text"]
        if transport == "run-json":
            response = client.post("/v1/bot-tools", json={"reference": reference if credential else "invalid",
                                                          "tool": name, "args": args})
        else:
            auth = issue_http.machine if shared else {"X-Workspace-Token": "issue-device-token"}
            response = client.post("/v1/bot-tools/agent", params={"network": workspace_id},
                                   headers=auth if credential else {},
                                   json={"tool": name, "args": args, "agent_name": "nok",
                                         **({"requester": asker} if has_requester else {}),
                                         "channel": context.removeprefix("channel/")})
            if not credential:
                assert response.status_code == 403
                return False, response.json()["detail"]
        result = saved(response)
        if raw:
            return result
        return result["ok"], result["text"]

    return call


@pytest.mark.parametrize("transport", ["mcp", "run-json", "network"])
def test_six_bot_issue_tools_translate_each_transport_to_memory_operations(issue_http, bot_tool, transport):
    issue_http.issues.issues.clear()
    issue_http.boards.boards.clear()
    assert bot_tool(transport, "workspace_create_issue", {"title": "Denied"}, credential=False)[0] is False
    ok, opened = bot_tool(transport, "workspace_create_issue", {
        "title": "Review stock", "description": "All warehouses", "board": "Shipping", "create_board": True, "assignee": "asker",
        "room": "owner-only", "channel_name": "owner-only",
    })
    assert ok and 'Opened issue #1 "Review stock" on the new board "Shipping"' in opened
    ok, boards = bot_tool(transport, "workspace_list_boards", {})
    assert ok
    if transport == "network":
        assert boards == "Boards: Team issues; Shipping"
    else:
        assert "Team issues (id team)" in boards and "Shipping (id " in boards
    ok, moved = bot_tool(transport, "workspace_update_issue", {"number": 1, "status": "verifying"})
    assert ok and "open → verifying" in moved
    issue, = issue_http.issues.issues.values()
    issue_http.issues.issues["done"] = Card("done", 2, issue.board_id, "closed", title="Resolved stock", assignee=issue.assignee)
    issue_http.issues.issues["peer"] = Card("peer", 3, issue.board_id, title="Peer stock", assignee="human:peer@issue.test")
    issue_http.issues.issues["older"] = Card("older", 4, issue.board_id, title="Older stock", assignee=issue.assignee,
                                           updated_at=issue.created_at.replace(year=2020))
    issue_http.boards.boards["inbox"] = Board("inbox", "Inbox", issue.created_by)
    issue_http.issues.issues["other-board"] = Card("other-board", 5, "inbox", "verifying", title="Other board stock",
                                                  assignee=issue.assignee, updated_at=issue.updated_at + timedelta(seconds=1))
    ok, listed = bot_tool(transport, "workspace_list_issues", {"board": "shipping", "assignee": "asker", "limit": 1})
    assert ok and "#1 Review stock | verifying | Shipping" in listed
    assert "2 matching" in listed and "Cursor:" in listed
    assert all(title not in listed for title in ("Resolved stock", "Peer stock", "Older stock", "Other board stock"))
    ok, active = bot_tool(transport, "workspace_list_issues", {})
    assert ok and "#1 Review stock | verifying" in active and "Resolved stock" not in active
    ok, explicit = bot_tool(transport, "workspace_list_issues", {"status": "verifying"})
    assert ok and "#1 Review stock | verifying" in explicit and "Peer stock" not in explicit
    issue.participants.append({"source": "openagents:nok", "name": "นก"})
    catalog = set(issue_http.issues.room_catalog)
    before = issue_http.work.committed
    comments = [(False, "#1", "Stock checked. @nok")]
    if transport == "network":
        comments = [(True, "#1", "Stock checked from the workspace. @nok"), (False, 1, "Stock checked. @nok")]
    for count, (shared, number, comment) in enumerate(comments, start=1):
        assert bot_tool(transport, "workspace_comment_issue", {"number": number, "text": comment}, shared=shared) == (
            True, 'Commented on #1 "Review stock". Say #1 in your reply.',
        )
        stored = [row for row in issue_http.issues.comments[issue.id] if row.kind == "comment"]
        assert len(stored) == count
        note, = [row for row in stored if row.content == comment]
        assert (note.author, note.author_name, note.kind) == ("openagents:nok", "นก", "comment")
        ok, read = bot_tool(transport, "workspace_read_issue", {"number": 1}, shared=shared)
        assert ok and read.startswith("#1 Review stock | verifying | Shipping")
        assert "All warehouses" in read and "open → verifying" not in read
        line, = [line for line in read.splitlines() if f"id {note.id})" in line]
        assert line.startswith("- นก (@nok, ") and line.endswith(f": {comment}")
    assert issue_http.discussion.signals.activities == [
        (issue.id, IssueAuthor("openagents:nok", "นก"), comment, "commented on") for _, _, comment in comments
    ]
    assert set(issue_http.issues.room_catalog) == catalog
    assert issue_http.work.committed == before + len(comments)
    assert bot_tool(transport, "workspace_comment_issue", {"number": 1, "text": " "})[0] is False
    assert bot_tool(transport, "workspace_comment_issue", {"number": 9, "text": "Still pending"})[0] is False
    assert bot_tool(transport, "workspace_read_issue", {"number": 99})[0] is False
    assert bot_tool(transport, "workspace_update_issue", {"number": 1, "assignee": "asker"}) == (
        True, "#1 already is that way; nothing changed.",
    )
    prefix = '"absent@issue.test" is not a person of this team. Use "asker", a team member\'s id (workspace_list_people) or email, '
    for tool, args, ending in (
        ("workspace_update_issue", {"number": 1}, 'or "none".'),
        ("workspace_create_issue", {"title": "Invalid assignee"}, "or leave assignee out."),
    ):
        refused = bot_tool(transport, tool, {**args, "assignee": "absent@issue.test"}, raw=True)
        text = prefix + ending
        expected = ({"isError": True, "content": [{"type": "text", "text": text}]} if transport == "mcp"
                    else {"ok": False, "text": text})
        assert refused == expected
    assert (issue.number, issue.created_by, issue.assignee, issue.status) == (1, "openagents:nok", "human:author@issue.test", "verifying")
    assert [linked.name for linked in issue_http.issues.linked_rooms(issue)] == ["general"]
    assert issue_http.discussion.rooms.posts == []


@pytest.mark.parametrize("transport", ["run-json", "network"])
def test_bot_can_update_a_human_issue_without_a_requester(issue_http, bot_tool, transport):
    for changes, field, expected in (
        ({"board": "Shipping"}, "board_id", issue_http.board.id),
        ({"status": "closed"}, "status", "closed"),
        ({"board": "team"}, "board_id", None),
    ):
        ok, response = bot_tool(transport, "workspace_update_issue", {"number": 1, **changes}, has_requester=False)
        assert ok, response
        assert getattr(issue_http.issue, field) == expected


@pytest.mark.parametrize("owns_issue", [False, True], ids=["outsider", "creator"])
def test_issue_bot_assignment_receipt(issue_http, bot_tool, owns_issue):
    """The run-reference entry returns the original bot assignment refusal or success."""
    card = issue_http.issue
    card.title = "Check stock"
    card.created_by = "human:author@issue.test" if owns_issue else "human:creator@issue.test"
    card.assignee = None if owns_issue else "human:current@issue.test"

    result = bot_tool("run-json", "workspace_update_issue", {"number": 1, "assignee": "asker"}, raw=True)

    if owns_issue:
        assert result["ok"] is True and "given to" in result["text"]
    else:
        assert result == {"ok": False, "text": "Only whoever opened #1 or has it now may give it to someone else."}


def test_issue_board_tool_refuses_a_node_for_a_different_agent(issue_http, bot_tool, client):
    """A device cannot use the board tool as an agent registered elsewhere."""
    body = {"tool": "workspace_list_boards", "args": {}, "agent_name": "other", "channel": "general"}
    route = "/v1/bot-tools/agent"
    params = {"network": issue_http.network}

    denied = client.post(route, params=params, headers={"X-Workspace-Token": "issue-device-token"}, json=body)
    assert (denied.status_code, denied.json()["detail"]) == (403, "This computer does not run that agent")
    allowed = client.post(route, params=params, headers=issue_http.machine, json=body)
    assert saved(allowed)["ok"] is True


@pytest.mark.parametrize("transport", ["network", "run-json", "mcp"])
def test_bot_issue_creation_uses_the_transport_room_in_its_receipt(issue_http, bot_tool, transport):
    """Create takes its linked room from the call context and keeps the issued receipt."""
    issue_http.issues.issues.clear()
    if transport == "network":
        linked, absent, expected = "owner-only", "unknown-room", "owner-only"
    else:
        linked, absent, expected = "channel/general", "human:author@issue.test", "general"
    args = {"title": "Compare counts", "room": "owner-only", "channel": "owner-only", "channel_name": "owner-only"}
    for number, context in enumerate((linked, absent), 1):
        ok, receipt = bot_tool(transport, "workspace_create_issue", args, context=context, shared=True)
        assert ok and receipt == (
            f'Opened issue #{number} "Compare counts" on "Team issues", linked to this thread. '
            f"Say #{number} in your reply."
        )

    first, second = issue_http.issues.issues.values()
    assert [room.name for room in issue_http.issues.linked_rooms(first)] == [expected]
    assert issue_http.issues.linked_rooms(second) == []
