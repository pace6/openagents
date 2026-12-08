"""Wire assertions against the application operations with memory ports."""

from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.boundary import issues as boundary
from app.business.issue_discussion import FileView, ParticipantFact
from app.business.issues import IssueAuthor, IssueFileFact, IssueLaneQuery, IssueOperations, TEAM_BOARD
from app.models import CloudAgentConfig, Node, Workspace, WorkspaceMember
from app.services import bot_issues
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.fakes.issues import (
    Board, Card, File, MemoryAttachments, MemoryBoards, MemoryBridges, MemoryIssues, MemoryRooms, MemorySignals,
    MemoryWork, issue_service, room,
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
    operations = IssueOperations(work, issues, boards, MemorySignals(work), MemoryAttachments(),
                                 rooms, bridges, rooms, bridges, bridges)
    discussion, _, _ = issue_service(issues=issues)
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
                              issue=issue, board=board, boards=boards, work=work, discussion=discussion)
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


def test_issue_list_rejects_unbound_column_pagination_and_an_unknown_board(issue_http):
    unbound = issue_http.request("GET", per_column="true")
    assert (unbound.status_code, unbound.json()["detail"]) == (422, "Column pagination requires a Kanban board")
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
    assert saved(issue_http.request("GET", "/1", headers=issue_http.viewer))["can_delete"] is False
    page = saved(issue_http.request("GET", headers=issue_http.machine, kanban="true"))
    assert page["issues"][0]["can_drag"] is True and page["issues"][0]["can_delete"] is False
    sign_in = issue_http.request("GET", headers=issue_http.machine, assigned_to_me="true")
    assert (sign_in.status_code, sign_in.json()["detail"]) == (401, "Sign in to view issues assigned to you")


def test_issue_board_list_version_and_labels_wire(issue_http, sign_in):
    card, board, records = issue_http.issue, issue_http.board, issue_http.issues
    records.issues.clear()
    issue_http.boards.boards.clear()
    team = {"id": "team", "name": "Team issues", "default": True, "active_count": 0, "can_manage": False}
    assert saved(issue_http.request("GET", "/boards"))["boards"] == [team]
    records.issues[card.id] = card
    records.issues["shipping-card"] = Card("shipping-card", 2, board.id)
    issue_http.boards.boards[board.id] = board
    admin = sign_in({"id": issue_http.network}, "other-admin", "admin")
    for headers, manages in ((issue_http.member, True), (admin, True), (issue_http.machine, False),
                             (issue_http.viewer | issue_http.machine, False)):
        assert saved(issue_http.request("GET", "/boards", headers=headers))["boards"] == [
            {**team, "active_count": 1},
            {"id": "board", "name": "Shipping", "default": False, "active_count": 1,
             "created_by": card.created_by, "can_manage": manages},
        ]
        assert saved(issue_http.request("GET", "/labels", headers=headers)) == {"labels": ["Release"]}
        detail = saved(issue_http.request("GET", "/1", headers=headers))
        assert (detail["id"], detail["can_delete"]) == ("card", manages)
        assert saved(issue_http.request("GET", "/board-version", headers=headers, board="team")) == {
            "version": f"1/{card.updated_at.isoformat()}",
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


def test_create_rename_delete_board_wire(issue_http):
    created = saved(issue_http.request("POST", "/boards", body={"name": " Product   reports "}))
    board_id = created["id"]
    assert (created["name"], created["active_count"], created["can_manage"]) == ("Product reports", 0, True)
    assert saved(issue_http.request("PATCH", f"/boards/{board_id}", body={"name": "Archive"})) == {
        "id": board_id, "name": "Archive",
    }
    issue_http.issue.board_id = board_id
    assert saved(issue_http.request("DELETE", f"/boards/{board_id}")) == {
        "id": board_id, "deleted": True, "moved_issues": 1,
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
    denied_due_date = [
        issue_http.request("PATCH", "/card", headers=headers, body={"due_date": "2028-02-29", "source": source})
        for headers, source in (
            (issue_http.machine, issue_http.issue.created_by),
            (issue_http.member, "human:author@issue.test"),
        )
    ]
    due_date_refusal = {"detail": "Only the person who opened this issue or a workspace admin can change its due date"}
    assert [(response.status_code, response.json()) for response in denied_due_date] == [
        (403, due_date_refusal), (403, due_date_refusal),
    ]
    assert issue_http.issue.due_date is None
    wrong = issue_http.request("PATCH", "/card", headers=issue_http.member,
                               body={**payload, "assignee": "human:author@issue.test"})
    assert wrong.status_code == 403
    assert wrong.json()["detail"] == "You do not have permission to reassign this issue"
    changed = saved(issue_http.request("PATCH", "/card", headers=admin | issue_http.machine, body={
        **payload, "due_date": "2028-02-29", "assignee": "human:author@issue.test",
    }))
    assert (changed["due_date"], changed["assignee"], changed["assignee_name"]) == ("2028-02-29", "human:author@issue.test", "Author")
    cleared = saved(issue_http.request("PATCH", "/card", headers=owner | issue_http.machine, body={
        **payload, "due_date": None, "assignee": None,
    }))
    assert (cleared["due_date"], cleared["assignee"], cleared["assignee_name"]) == (None, None, None)
    history = saved(issue_http.request("GET", "/card"))["comments"]
    assert sorted((row["kind"], row["content"], row["author"], row["author_name"]) for row in history) == sorted([
        ("due_date", "2028-02-29", "human:admin@issue.test", "Admin"),
        ("activity", "assigned this issue to Author", "human:admin@issue.test", "Admin"),
        ("due_date", "", "human:owner@issue.test", "Owner"),
        ("activity", "removed the assignment", "human:owner@issue.test", "Owner"),
    ])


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
    assert request("POST", "/card/links", body={"channel_name": "unseeded"}).status_code == 404
    foreign = room("foreign-room", workspace_id="elsewhere")
    issue_http.issues.room_catalog[foreign.id] = foreign
    issue_http.issues.room_links["card"].append(foreign)
    assert request("POST", "/card/links", body={"channel_name": foreign.name}).status_code == 404
    assert saved(request("POST", "/card/links", body={"channel_name": "shipping-room"})) == {"linked": True}
    ben = sign_in({"id": issue_http.network}, "ben")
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


def test_issue_participant_wire_refuses_invalid_kind_and_missing_issue(issue_http):
    request = issue_http.request
    malformed = request("POST", "/card/participants", body={"participants": [{"kind": "group", "id": "all"}]})
    assert malformed.status_code == 422
    missing = request("POST", "/unknown/participants", body={"participants": [{"kind": "agent", "id": "agent-alpha"}]})
    assert (missing.status_code, missing.json()["detail"]) == (404, "Issue not found")
    assert issue_http.issue.participants == [] and issue_http.work.committed == 0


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
    response = issue_http.request(method, path, body=body, headers=issue_http.viewer | issue_http.machine)
    assert (response.status_code, response.json()["detail"]) == (
        403, "You do not have access to this action in this workspace",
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

    def call(transport, name, args, credential=True, context="channel/general", shared=False, *, raw=False):
        reference = bot_issues.run_reference(config, context, f"human:{asker}")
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
                                   json={"tool": name, "args": args, "agent_name": "nok", "requester": asker,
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
    for shared, number, comment in comments:
        assert bot_tool(transport, "workspace_comment_issue", {"number": number, "text": comment}, shared=shared) == (
            True, 'Commented on #1 "Review stock". Say #1 in your reply.',
        )
        note = next(row for row in issue_http.issues.comments[issue.id] if row.content == comment)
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
    prefix = '"absent@issue.test" is not a person of this team. Use "asker", a team member\'s email, '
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


def test_agent_network_issue_tool_rejects_a_different_agents_device(client, issue_http, bot_tool):
    arguments = {"tool": "workspace_list_boards", "args": {}, "agent_name": "other", "channel": "general"}
    url = f"/v1/bot-tools/agent?network={issue_http.network}"
    mismatch = client.post(url, headers={"X-Workspace-Token": "issue-device-token"}, json=arguments)
    assert (mismatch.status_code, mismatch.json()["detail"]) == (403, "This computer does not run that agent")
    assert saved(client.post(url, headers=issue_http.machine, json=arguments))["ok"] is True


@pytest.mark.parametrize("transport, context, linked", [
    ("network", "owner-only", "owner-only"),
    ("network", "unknown-room", None),
    ("run-json", "human:author@issue.test", None),
    ("mcp", "human:author@issue.test", None),
])
def test_bot_create_reports_linking_even_when_the_room_is_absent(issue_http, bot_tool, transport, context, linked):
    ok, receipt = bot_tool(transport, "workspace_create_issue", {
        "title": "Compare counts", "room": "owner-only", "channel": "owner-only", "channel_name": "owner-only",
    }, context=context, shared=transport == "network")
    assert ok
    assert receipt == 'Opened issue #2 "Compare counts" on "Team issues", linked to this thread. Say #2 in your reply.'
    opened = issue_http.issues.get(2)
    assert [room.name for room in issue_http.issues.linked_rooms(opened)] == ([linked] if linked else [])
    assert issue_http.issues.linked_rooms(issue_http.issue) == []
