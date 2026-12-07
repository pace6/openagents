from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.business.conversations import Message
from app.business.issue_discussion import (
    WORK_FAILED, CommentDraft, FileView, IssueDiscussions, KnowledgeView, RequestRight,
    effective_roster, mentioned_issue_agents, request_access_from_facts,
)
from app.business.issues import IssueAttachmentReader, IssueAuthor, IssueRejected


ALICE = IssueAuthor("human:alice@example.net", "Alice")
BOT = IssueAuthor("openagents:agent-alpha", "Alpha")
READER = IssueAttachmentReader("human", "alice@example.net")
ROTATION = SimpleNamespace(agent_name="agent-alpha", status="active", owner_email="owner@example.net")


def room(name, *, service=None, status="active"):
    return SimpleNamespace(id=name, name=name, status=status, service_id=service,
                           last_event_at=1, created_at=datetime.now(timezone.utc),
                           participants=[ROTATION])


def test_effective_roster_precedence_and_tombstone():
    history = [ALICE, IssueAuthor("human:bob@example.net", "Bob"), BOT]
    explicit = [{"source": ALICE.source, "name": "Alice (team)"},
                {"source": BOT.source, "name": "Removed agent", "removed": True}]
    assert effective_roster(ALICE, history, [room("old-work")], explicit) == [
        {"source": ALICE.source, "name": "Alice (team)"},
        {"source": "human:bob@example.net", "name": "Bob"},
    ]
    explicit[-1] = {"source": BOT.source, "name": "Lead agent"}
    assert effective_roster(ALICE, history, [room("old-work")], explicit)[-1] == explicit[-1]


@pytest.mark.parametrize("text", [
    "mail@agent-alpha.example.net",
    "@agent-alpha-longer",
    "@agent-alpha.ext",
    "This is code: \x60@agent-alpha\x60",
    "\x60\x60\x60python\n@agent-alpha\n\x60\x60\x60",
    "A quote follows\n> @agent-alpha investigate",
])
def test_passive_mentions_do_not_select_an_agent(text):
    assert mentioned_issue_agents(text, ["agent-alpha"]) == []


def test_exact_mentions_match_once_in_candidate_order():
    assert mentioned_issue_agents("@agent-beta then (@agent-alpha), again @agent-alpha.",
                                  ["agent-alpha", "agent-beta"]) == ["agent-alpha", "agent-beta"]


@pytest.mark.parametrize("status,personal,grant,has_roster,setting,expected", [
    ("active", False, False, True, "approval", "approval"),
    ("active", False, False, True, "yes", "yes"),
    ("active", False, False, False, "yes", "no"),
    ("active", False, True, False, "no", "yes"),
    ("active", True, True, True, "yes", "no"),
    ("removed", False, True, True, "yes", "no"),
])
def test_issue_request_permission(status, personal, grant, has_roster, setting, expected):
    agent = SimpleNamespace(agent_name=ROTATION.agent_name, status=status, owner_email=ROTATION.owner_email)
    sources = {ALICE.source, f"human:{ROTATION.owner_email}", BOT.source} if has_roster else {ALICE.source, BOT.source}
    assert request_access_from_facts(agent, READER.email, RequestRight(personal, grant), sources, setting) == expected


class MemoryWork:
    def __init__(self):
        self.pending = []
        self.commits = []
        self.rollbacks = []
        self.written = False

    def open(self):
        assert not self.pending
        self.written = False

    def write(self):
        self.written = True

    def stage(self, value):
        self.pending.append(value)

    def commit(self):
        assert self.written, "The operation did not mark the transaction for commit"
        self.commits.append(self.pending[:])
        self.pending.clear()

    def rollback(self):
        self.rollbacks.append(self.pending[:])
        self.pending.clear()


class MemoryIssues:
    def __init__(self, work):
        self.work = work
        self.issue = SimpleNamespace(id="issue", title="Review", description="Check the evidence",
                                     status="open", created_by=ALICE.source, created_by_name=ALICE.name,
                                     assignee=None, participants=[{"source": BOT.source, "name": BOT.name}],
                                     file_ids=[], knowledge_ids=[], closed_at=None)
        self.rooms = []

    def get(self, key, *, lock=False):
        assert key == self.issue.id
        return self.issue

    def linked_rooms(self, issue):
        return self.rooms[:]

    def agent(self, name):
        assert name == ROTATION.agent_name
        return ROTATION

    def link_room(self, issue, room_id):
        self.rooms.append(room(room_id))
        self.work.stage("issue link")

    def save(self, issue):
        self.work.stage(f"status: {issue.status}")


class MemoryDiscussion:
    def __init__(self, work, issues):
        self.work = work
        self.issues = issues

    def room(self, name):
        return room(name)

    def authors(self, issue):
        return []

    def active_agents(self):
        return [ROTATION]

    def append(self, issue, author, text, file_ids, source_event_id):
        self.work.stage("comment")
        return {"content": text}

    def comment_receipt(self, comment):
        return comment

    def latest(self, rooms):
        return {room.name: {"content": room.name} for room in rooms}

    def discussion(self, issue, rooms, limit=None):
        return [{"content": room.name, "file_ids": ["visible", "hidden"], "author": BOT.source,
                 "author_name": BOT.name} for room in rooms]

    def sharing(self, issue, email):
        return "approval" if email == ROTATION.owner_email else "no"

    def issue_by_id(self, key):
        return self.issues.get(key)

    def ordered_files(self, ids):
        assert not ids
        return []

    def knowledge_references(self, ids):
        assert not ids
        return []


class MemoryAccess:
    def __init__(self, work, allowed):
        self.work = work
        self.allowed = allowed
        self.commits_before_request_check = []

    def can_view_room(self, reader, name):
        return name != "private"

    def can_request(self, agent, email):
        self.commits_before_request_check.append(len(self.work.commits))
        return RequestRight(False, self.allowed)

    def public_room(self, room):
        return room.name != "private"

    def owner_name(self, email):
        return "The agent owner"

    def file_facts(self, ids, reader):
        return [(FileView(id_, f"{id_}.txt", "text/plain", 5), id_ == "visible") for id_ in ids]

    def knowledge_facts(self, ids, reader):
        return [(KnowledgeView(id_, id_, id_), id_ == "allowed") for id_ in ids]


class MemorySignals:
    def __init__(self, work):
        self.work = work

    def activity(self, *_):
        self.work.stage("activity")


class MemoryBridges:
    def discussion_approvals(self, rooms):
        return [room.name for room in rooms]


class MemoryRooms:
    def __init__(self, work, failure):
        self.work = work
        self.failure = failure

    def workspace_credential_facts(self):
        return False, True, False

    def stage_room(self, request):
        self.work.stage("room creation")
        return "issue-work-new"

    def stage_post(self, room, request, text, files):
        self.work.stage("kickoff")
        if self.failure:
            raise IssueRejected("invalid", "Could not save kickoff")
        return Message("msg", "workspace", "workspace.message.posted", request.author.source,
                       f"channel/{room}", 23, {"content": text}, {}, "network")


def issue_service(*, allowed=True, failure=False):
    work = MemoryWork()
    issues = MemoryIssues(work)
    operation = IssueDiscussions(work, issues, MemoryDiscussion(work, issues), MemoryAccess(work, allowed),
                                 None, MemorySignals(work), MemoryBridges(), MemoryRooms(work, failure))
    return operation, work, issues


def test_hidden_work_and_unreadable_attachments_do_not_enter_readback():
    operation, _, issues = issue_service()
    issues.rooms = [room("public"), room("private")]
    issues.issue.file_ids = ["visible", "hidden"]
    issues.issue.knowledge_ids = ["allowed", "other"]
    result = operation.read_discussion("issue", READER)
    assert [item.name for item in result.rooms] == ["public"]
    assert list(result.latest) == ["public"]
    assert result.approvals == ["public"]
    assert [item["content"] for item in result.comments] == ["public"]
    assert [file.file_id for file in result.comments[0]["attachments"]] == ["visible"]
    assert [file.file_id for file in result.attachments] == ["visible"]
    assert [entry.id for entry in result.knowledge] == ["allowed"]


def test_new_work_commits_comment_room_link_post_and_status_separately():
    operation, work, _ = issue_service()
    result = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert result.dispatch_error is None
    assert result.channel == "issue-work-new" and result.wake.target == "channel/issue-work-new"
    assert work.commits == [["comment", "activity"], ["room creation"], ["issue link"], ["kickoff"],
                            ["status: in_progress"]]


def test_failed_kickoff_does_not_undo_comment_room_or_link():
    operation, work, issues = issue_service(failure=True)
    result = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert result.dispatch_error == WORK_FAILED and result.wake is None
    assert result.comment == {"content": "@agent-alpha check this"}
    assert issues.issue.status == "open"
    assert work.commits == [["comment", "activity"], ["room creation"], ["issue link"]]
    assert work.rollbacks == [["kickoff"]]


def test_continuation_omits_room_and_link_commits():
    operation, work, issues = issue_service()
    issues.rooms = [room("existing-work"), room("private")]
    result = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert result.channel == "existing-work"
    assert result.wake.payload["content"] == "@agent-alpha check this"
    assert work.commits == [["comment", "activity"], ["kickoff"], ["status: in_progress"]]


def test_request_refusal_keeps_the_comment_and_does_not_start_work():
    operation, work, _ = issue_service(allowed=False)
    result = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert "agent-alpha wasn’t asked to work. Ask The agent owner" in result.dispatch_error
    assert result.channel is None and result.wake is None
    assert work.commits == [["comment", "activity"]]
    assert operation.access.commits_before_request_check == [1]
