"""Wire assertions against the application operations with memory ports."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from app.boundary import issues as boundary
from app.business.issue_discussion import ParticipantFact
from app.business.issues import IssueAuthor, IssueOperations, TEAM_BOARD
from app.models import CloudAgentConfig, Node, Workspace, WorkspaceMember
from app.services import bot_issues
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.fakes.issues import (
    Board, Card, MemoryAttachments, MemoryBoards, MemoryBridges, MemoryIssues, MemoryRooms, MemorySignals,
    MemoryWork, issue_service,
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
    issue = issues.issues["card"] = Card("card", 1, None, created_by="human:author@issue.test", labels=["Release"])
    board = boards.boards["board"] = Board("board", "Shipping", issue.created_by)
    rooms, bridges = MemoryRooms(calls), MemoryBridges(calls)
    operations = IssueOperations(work, issues, boards, MemorySignals(work), MemoryAttachments(),
                                 rooms, bridges, rooms, bridges, bridges)
    discussion, _, _ = issue_service(issues=issues)
    discussion.access.participants[("human", "new@example.net")] = ParticipantFact("New")
    original = boundary._operations, boundary._discussion, boundary._open_scope
    boundary.bind_issues(operations, discussion, lambda *_: nullcontext())

    def request(method, path="", *, body=None, headers=member, **query):
        return client.request(method, f"/v1/issues{path}", params={"network": network, **query},
                              headers=headers, json=body)

    try:
        yield SimpleNamespace(request=request, network=network, viewer=viewer, machine={"X-Workspace-Token": token}, issues=issues,
                              issue=issue, board=board, boards=boards, work=work, discussion=discussion)
    finally:
        boundary.bind_issues(*original)


def test_list_issue_query_and_response(issue_http):
    issue_http.issue.due_date = issue_http.issue.created_at.date()
    result = saved(issue_http.request("GET", q="  %_ ", assigned_to_me="true", assignee="human:OTHER@test",
                                     active_only="true", kanban="true", board=TEAM_BOARD, per_column="true",
                                     offset=0, limit=5))
    query, board_id = issue_http.issues.last_query
    assert (query.offset, query.limit, query.filters.board, board_id) == (0, 5, "team", None)
    assert (query.filters.text, query.filters.assignees, query.filters.active) == (
        "%_", ("human:author@issue.test", "human:other@test"), True,
    )
    (row,) = result["issues"]
    assert (row["number"], row["can_drag"], row["can_delete"]) == (1, True, True)
    assert row["due_date"] == issue_http.issue.due_date.isoformat()
    assert result["next_offset"] is None and result["next_in_column"] == {}


def test_issue_list_rejects_unbound_column_pagination_and_an_unknown_board(issue_http):
    unbound = issue_http.request("GET", per_column="true")
    assert (unbound.status_code, unbound.json()["detail"]) == (422, "Column pagination requires a Kanban board")
    unknown = issue_http.request("GET", board="missing")
    assert (unknown.status_code, unknown.json()["detail"]) == (404, "Issue board not found")


def test_issue_list_denies_missing_credentials_and_allows_viewer_reads(issue_http):
    denied = issue_http.request("GET", headers={})
    assert (denied.status_code, denied.json()["detail"]) == (403, "You do not have access to this action in this workspace")
    page = saved(issue_http.request("GET", headers=issue_http.viewer | issue_http.machine, kanban="true"))
    assert page["issues"][0]["can_drag"] is False and page["issues"][0]["can_delete"] is False
    assert saved(issue_http.request("GET", "/1", headers=issue_http.viewer))["can_delete"] is False
    page = saved(issue_http.request("GET", headers=issue_http.machine, kanban="true"))
    assert page["issues"][0]["can_drag"] is True and page["issues"][0]["can_delete"] is False
    sign_in = issue_http.request("GET", headers=issue_http.machine, assigned_to_me="true")
    assert (sign_in.status_code, sign_in.json()["detail"]) == (401, "Sign in to view issues assigned to you")


def test_issue_board_list_version_and_labels_wire(issue_http):
    assert saved(issue_http.request("GET", "/boards"))["boards"] == [
        {"id": "team", "name": "Team issues", "default": True, "active_count": 1, "can_manage": False},
        {"id": "board", "name": "Shipping", "default": False, "active_count": 0,
         "created_by": issue_http.issue.created_by, "can_manage": True},
    ]
    assert saved(issue_http.request("GET", "/board-version", board="team")) == {
        "version": f"1/{issue_http.issue.updated_at.isoformat()}",
    }
    assert saved(issue_http.request("GET", "/labels")) == {"labels": ["Release"]}
    assert issue_http.request("GET", "/labels", headers={"X-Workspace-Token": "invalid"}).status_code == 403


def test_issue_creation_uses_signed_author_and_serializes_the_new_card(issue_http):
    card = saved(issue_http.request("POST", body={"title": "  New issue ", "description": " Notes ",
                                                 "source": "openagents:spoofed", "board_id": "board"}))
    assert (card["number"], card["title"], card["description"], card["created_by"], card["board_id"]) == (
        2, "New issue", "Notes", "human:author@issue.test", "board",
    )
    assert issue_http.work.committed == 1


def test_issue_creation_validation_and_unknown_board_wire(issue_http):
    for payload in ({}, {"title": " "}, {"title": "x" * 241}):
        refused = issue_http.request("POST", body=payload)
        assert refused.status_code == 422
    unknown = issue_http.request("POST", body={"title": "Task", "board_id": "missing"})
    assert (unknown.status_code, unknown.json()["detail"]) == (404, "Issue board not found")
    unavailable = issue_http.request("POST", body={"title": "Task", "channel_name": "foreign-room"})
    assert (unavailable.status_code, unavailable.json()["detail"]) == (404, "Thread not found")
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
    result = saved(issue_http.request("PATCH", "/1", body={"status": "closed", "due_date": "2026-12-08",
                                                         "labels": [" Release ", "release", " QA "]}))
    assert (result["id"], result["status"], result["due_date"], result["labels"]) == (
        "card", "closed", "2026-12-08", ["Release", "QA"],
    )
    assert saved(issue_http.request("PATCH", "/1", body={"due_date": "2026-01-01"}))["due_date"] == "2026-01-01"
    assert saved(issue_http.request("GET", headers=issue_http.viewer))["issues"][0]["due_date"] == "2026-01-01"
    assert saved(issue_http.request("PATCH", "/1", body={"due_date": None}))["due_date"] is None


def test_issue_read_and_update_map_missing_and_invalid_inputs(issue_http):
    assert issue_http.request("GET", "/2").status_code == 404
    change = issue_http.request("PATCH", "/unknown", body={"title": "Renamed"})
    assert (change.status_code, change.json()["detail"]) == (404, "Issue not found")
    fields_to_refuse = [{"status": "invalid"}, {"status": "checking"}, {"title": " "}, {"labels": [" "]}]
    fields_to_refuse += [{"due_date": value} for value in (
        "2026-02-29", "2026-13-01", "2026-1-01", "2026-01-01T00:00:00Z", "", 1792895521, True,
    )]
    for fields in fields_to_refuse:
        assert issue_http.request("PATCH", "/card", body=fields).status_code == 422
    assert saved(issue_http.request("GET", "/card"))["due_date"] is None


def test_issue_move_and_delete_wire(issue_http):
    conflict = issue_http.request("POST", "/card/move", body={"board": "board", "status": "verifying"})
    assert (conflict.status_code, conflict.json()["detail"]) == (409, "The issue has moved to another board")
    moved = saved(issue_http.request("POST", "/card/move", body={"board": "team", "status": "verifying"}))
    assert (moved["id"], moved["status"]) == ("card", "verifying")
    assert issue_http.request("DELETE", "/card", headers=issue_http.machine).status_code == 403
    assert saved(issue_http.request("DELETE", "/card")) == {"id": "card", "deleted": True}
    assert issue_http.issues.issues == {}


def test_issue_discussion_comment_link_and_roster_wire(issue_http):
    request = issue_http.request
    assert request("POST", "/card/comments", body={"content": " "}).status_code == 422
    assert request("POST", "/card/comments", body={"content": "see", "file_ids": [f"f{i}" for i in range(21)]}).status_code == 422
    assert request("POST", "/unknown/comments", body={"content": "no"}).status_code == 404
    comment = saved(request("POST", "/card/comments", body={"content": "Please check"}))
    assert comment == {"content": "Please check"}
    assert saved(request("POST", "/card/links", body={"channel_name": "shipping-room"})) == {"linked": True}
    roster = saved(request("POST", "/card/participants", body={"participants": [{"kind": "human", "id": "new@example.net"}]}))
    assert {"source": "human:new@example.net", "name": "New"} in roster["participants"]
    assert saved(request("POST", "/card/participants/remove", body={"kind": "agent", "id": "agent-alpha"})) == {"removed": True}
    assert saved(request("PATCH", "/card/my-agent-sharing", body={"mode": "approval"})) == {"mode": "approval"}
    assert issue_http.work.committed == 5


def test_machine_issue_writes_keep_the_supplied_author_name(issue_http):
    issue = saved(issue_http.request("POST", headers=issue_http.machine, body={
        "title": "A machine-created issue", "source": "human:alice", "source_name": "Alice",
    }))
    assert (issue["created_by"], issue["created_by_name"]) == ("human:alice", "Alice")
    data = saved(issue_http.request("POST", f"/{issue['id']}/comments", headers=issue_http.machine, body={
        "content": "Let's discuss", "source": "human:bob-id", "source_name": "Bob",
    }))
    assert data == {"content": "Let's discuss"}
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
    def call(transport, name, args, credential=True, context="channel/general"):
        reference = bot_issues.run_reference(config, context, f"human:{asker}")
        if transport == "mcp":
            response = client.post("/v1/mcp/bot", headers={"Authorization": f"Bearer {reference}"} if credential else {},
                                   json={"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                         "params": {"name": name, "arguments": args}})
            assert response.status_code == 200, response.text
            wire = response.json()
            assert (wire["jsonrpc"], wire["id"]) == ("2.0", 7)
            result = wire["result"]
            return not result["isError"], result["content"][0]["text"]
        if transport == "run-json":
            response = client.post("/v1/bot-tools", json={"reference": reference if credential else "invalid",
                                                          "tool": name, "args": args})
        else:
            response = client.post("/v1/bot-tools/agent", params={"network": workspace_id},
                                   headers={"X-Workspace-Token": "issue-device-token"} if credential else {},
                                   json={"tool": name, "args": args, "agent_name": "nok", "requester": asker,
                                         "channel": context.removeprefix("channel/")})
            if not credential:
                assert response.status_code == 403
                return False, response.json()["detail"]
        result = saved(response)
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
    ok, listed = bot_tool(transport, "workspace_list_issues", {"board": "shipping", "assignee": "asker"})
    assert ok and "#1 Review stock | verifying | Shipping" in listed
    assert bot_tool(transport, "workspace_comment_issue", {"number": 1, "text": "Stock checked. @nok"})[0] is True
    assert bot_tool(transport, "workspace_comment_issue", {"number": 1, "text": " "})[0] is False
    assert bot_tool(transport, "workspace_comment_issue", {"number": 9, "text": "Still pending"})[0] is False
    ok, read = bot_tool(transport, "workspace_read_issue", {"number": 1})
    assert ok and read.startswith("#1 Review stock | verifying | Shipping")
    assert "All warehouses" in read and "Stock checked. @nok" in read and "id note-1" in read
    assert "open → verifying" not in read
    assert bot_tool(transport, "workspace_read_issue", {"number": 2})[0] is False
    assert bot_tool(transport, "workspace_update_issue", {"number": 1, "assignee": "asker"}) == (
        True, "#1 already is that way; nothing changed.",
    )
    refused, error = bot_tool(transport, "workspace_update_issue", {"number": 1, "assignee": "absent@issue.test"})
    assert not refused and error.endswith('Use "asker", a team member\'s email, or "none".')
    (issue,) = issue_http.issues.issues.values()
    assert (issue.number, issue.created_by, issue.assignee, issue.status) == (1, "openagents:nok", "human:author@issue.test", "verifying")
    assert [linked.name for linked in issue_http.issues.rooms] == ["general"]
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
    issue_http.issues.bot_linkable_rooms = {"general", "owner-only"}
    ok, receipt = bot_tool(transport, "workspace_create_issue", {
        "title": "Compare counts", "room": "owner-only", "channel": "owner-only", "channel_name": "owner-only",
    }, context=context)
    assert ok
    assert receipt == 'Opened issue #2 "Compare counts" on "Team issues", linked to this thread. Say #2 in your reply.'
    assert [room.name for room in issue_http.issues.rooms] == ([linked] if linked else [])
