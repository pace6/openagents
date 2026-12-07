from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.business.conversations import Message
from app.business.issue_discussion import (
    WORK_FAILED, CommentDraft, FileView, IssueCopyCollision, IssueDiscussions, KnowledgeView,
    ParticipantEntry, ParticipantFact, RequestRight,
    effective_roster, mentioned_issue_agents, request_access_from_facts,
)
from app.business.issues import IssueAttachmentReader, IssueAuthor, IssueRejected


ALICE = IssueAuthor("human:alice@example.net", "Alice")
BOT = IssueAuthor("openagents:agent-alpha", "Alpha")
READER = IssueAttachmentReader("human", "alice@example.net")
ROTATION = SimpleNamespace(agent_name="agent-alpha", status="active", owner_email="owner@example.net")
BETA = SimpleNamespace(agent_name="agent-beta", status="active", owner_email="beta-owner@example.net")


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
        self.copy_collision = False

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

    def commit_copy(self):
        if self.copy_collision:
            raise IssueCopyCollision()
        self.commit()


class MemoryIssues:
    def __init__(self, work):
        self.work = work
        self.issue = SimpleNamespace(id="issue", workspace_id="workspace", title="Review", description="Check the evidence",
                                     status="open", created_by=ALICE.source, created_by_name=ALICE.name,
                                     assignee=None, participants=[{"source": BOT.source, "name": BOT.name}],
                                     file_ids=[], knowledge_ids=[], closed_at=None)
        self.rooms = []
        self.agents = {ROTATION.agent_name: ROTATION, BETA.agent_name: BETA}
        self.saved_rosters = []

    def get(self, key, *, lock=False):
        assert key in (self.issue.id, "12")
        return self.issue

    def linked_rooms(self, issue):
        return self.rooms[:]

    def agent(self, name):
        return self.agents.get(name)

    def link_room(self, issue, room_id):
        self.rooms.append(room(room_id))
        self.work.stage("issue link")

    def save(self, issue):
        self.work.stage(f"status: {issue.status}")
        self.saved_rosters.append(issue.participants[:])

    def touch(self, issue):
        self.work.stage("activity time")


class MemoryDiscussion:
    def __init__(self, work, issues):
        self.work = work
        self.issues = issues
        self.sharing_reads = []
        self.copies = {}
        self.copy_lookups = []

    def room(self, name):
        return room(name)

    def authors(self, issue):
        return []

    def active_agents(self):
        return list(self.issues.agents.values())

    def event(self, event_id):
        return SimpleNamespace(id=event_id, network_id="workspace", target="channel/existing-work",
                               type="workspace.message.posted", source=BOT.source, payload={"content": "Found it"})

    def copied(self, issue_id, event_id):
        self.copy_lookups.append((issue_id, event_id))
        return self.copies.get((issue_id, event_id))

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
        self.sharing_reads.append((issue.id, email))
        return "approval" if email == ROTATION.owner_email else "no"

    def save_sharing(self, issue, email, mode):
        self.work.stage(("sharing", issue.id, email, mode))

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
        self.participants = {
            ("human", ALICE.source.removeprefix("human:")): ParticipantFact(ALICE.name),
            ("agent", "yumi"): ParticipantFact("Yumi", personal_assistant=True),
        }

    def participant(self, kind, key):
        return self.participants.get((kind, key))

    def can_view_room(self, reader, name):
        return name != "private"

    def can_request(self, agent, email):
        self.commits_before_request_check.append(len(self.work.commits))
        return RequestRight(False, self.allowed)

    def public_room(self, room):
        return room.name != "private"

    def owner_name(self, email):
        return "Beta owner" if email == BETA.owner_email else "The agent owner"

    def file_facts(self, ids, reader):
        return [(FileView(id_, f"{id_}.txt", "text/plain", 5), id_ == "visible") for id_ in ids]

    def knowledge_facts(self, ids, reader):
        return [(KnowledgeView(id_, id_, id_), id_ == "allowed") for id_ in ids]


class MemorySignals:
    def __init__(self, work):
        self.work = work

    def activity(self, *_):
        self.work.stage("activity")

    def participants_added(self, issue, author, recipients):
        self.work.stage(("participants added", recipients))

    def result_shared(self, *_):
        self.work.stage("result shared")


class MemoryBridges:
    def discussion_approvals(self, workspace, rooms):
        assert workspace == "workspace"
        return rooms

    def discussion_receipt(self, approval):
        return approval


class MemoryRooms:
    def __init__(self, work, failure, event_writes):
        self.work = work
        self.failure = failure
        self.event_writes = iter(event_writes)
        self.commits_before_authorization = []

    def workspace_id(self):
        return "workspace"

    def event_write_allowed(self):
        self.commits_before_authorization.append(len(self.work.commits))
        return next(self.event_writes)

    def stage_room(self, request):
        self.work.stage("room creation")
        return "issue-work-new"

    def stage_post(self, room, request, text, files, *, kickoff=False):
        self.work.stage("kickoff")
        if self.failure:
            raise IssueRejected("invalid", "Could not save kickoff")
        return Message("msg", "workspace", "workspace.message.posted", request.author.source,
                       f"channel/{room}", 23, {"content": text}, {}, "network")


def issue_service(*, allowed=True, failure=False, event_writes=(True, True)):
    work = MemoryWork()
    issues = MemoryIssues(work)
    operation = IssueDiscussions(work, issues, MemoryDiscussion(work, issues), MemoryAccess(work, allowed),
                                 None, MemorySignals(work), MemoryBridges(), MemoryRooms(work, failure, event_writes))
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


def test_last_denied_agent_supplies_the_warning():
    operation, work, issues = issue_service(allowed=False)
    issues.issue.participants.append({"source": "openagents:agent-beta", "name": "Beta"})
    receipt = operation.comment("issue", ALICE, READER, CommentDraft("@agent-beta then @agent-alpha check this"))
    assert receipt.dispatch_error == (
        "Your comment was posted, but agent-beta wasn’t asked to work. "
        "Ask Beta owner to enable sharing or require approval in this issue’s Details."
    )
    assert operation.access.commits_before_request_check == [1, 1]
    assert work.commits == [["comment", "activity"]]


def test_machine_skips_the_outer_request_check():
    operation, work, _ = issue_service(allowed=False)
    receipt = operation.comment("issue", ALICE, IssueAttachmentReader("machine"),
                                CommentDraft("@agent-alpha check this"))
    assert receipt.dispatch_error is None and receipt.wake is not None
    assert operation.access.commits_before_request_check == []
    assert work.commits[-2:] == [["kickoff"], ["status: in_progress"]]


@pytest.mark.parametrize(("event_writes", "prior_commits", "checks"), [
    ((False,), [], [1]),
    ((True, False), [["room creation"], ["issue link"]], [1, 3]),
])
def test_room_effect_rechecks_access_before_its_own_write(event_writes, prior_commits, checks):
    operation, work, issues = issue_service(event_writes=event_writes)
    receipt = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert receipt.dispatch_error == WORK_FAILED and receipt.wake is None and receipt.channel is None
    assert issues.issue.status == "open"
    assert work.commits == [["comment", "activity"], *prior_commits]
    assert [linked.name for linked in issues.rooms] == (["issue-work-new"] if prior_commits else [])
    assert operation.rooms.commits_before_authorization == checks


def test_copy_returns_a_stored_receipt_and_releases_the_issue_lock():
    operation, work, issues = issue_service()
    issues.rooms = [room("existing-work")]
    stored = {"id": "copied", "source_event_id": "event"}
    operation.discussion.copies[("issue", "event")] = stored
    receipt = operation.copy_linked_result("12", ALICE, READER, "event", CommentDraft("", file_ids=("bad",)))
    assert receipt.comment == stored
    assert work.rollbacks == [[]] and work.commits == []
    assert operation.discussion.copy_lookups == [("issue", "event")]


@pytest.mark.parametrize("winner_exists", [True, False], ids=["found-by-route-key", "numeric-route-miss"])
def test_copy_collision_uses_the_submitted_route_key(winner_exists):
    operation, work, issues = issue_service()
    issues.rooms = [room("existing-work")]
    work.copy_collision = True
    winner = {"id": "winner", "source_event_id": "event"}
    if winner_exists:
        operation.discussion.copies[("12", "event")] = winner
        receipt = operation.copy_linked_result("12", ALICE, READER, "event", CommentDraft(""))
        assert receipt.comment == winner
    else:
        with pytest.raises(IssueCopyCollision):
            operation.copy_linked_result("12", ALICE, READER, "event", CommentDraft(""))
    assert operation.discussion.copy_lookups == [("issue", "event"), ("12", "event")]
    assert work.rollbacks[0] == ["comment", "result shared"] and work.commits == []


@pytest.mark.parametrize(("agent", "reason"), [("yumi", "forbidden"), ("absent", "invalid")])
def test_participant_refusal_saves_none_of_the_entries(agent, reason):
    operation, work, issues = issue_service()
    previous = issues.issue.participants[:]
    entries = [ParticipantEntry("human", ALICE.source.removeprefix("human:")), ParticipantEntry("agent", agent)]
    with pytest.raises(IssueRejected) as error:
        operation.add_participants("issue", ALICE, entries)
    assert error.value.reason == reason
    assert issues.issue.participants == previous and issues.saved_rosters == []
    assert work.rollbacks == [[]] and work.commits == []


def test_add_participants_writes_the_roster_before_signalling():
    operation, work, issues = issue_service()
    operation.access.participants[("human", "reader@example.net")] = ParticipantFact("Reader")
    roster = operation.add_participants("issue", ALICE, [ParticipantEntry("human", " READER@example.net ")])
    assert roster[-1] == {"source": "human:reader@example.net", "name": "Reader"}
    assert issues.saved_rosters == [roster]
    assert work.commits == [["activity time", "status: open", ("participants added", {"reader@example.net"})]]


def test_remove_agent_persists_the_tombstone():
    operation, work, issues = issue_service()
    operation.remove_agent("issue", ParticipantEntry("agent", " agent-alpha "))
    assert issues.saved_rosters == [[{"source": BOT.source, "name": "agent-alpha", "removed": True}]]
    assert work.commits == [["activity time", "status: open"]]


def test_set_agent_sharing_persists_the_preference_and_roster_without_touching_activity():
    operation, work, issues = issue_service()
    operation.set_agent_sharing("issue", ALICE, "approval")
    assert issues.saved_rosters == [[{"source": BOT.source, "name": BOT.name},
                                     {"source": ALICE.source, "name": ALICE.name}]]
    assert work.commits == [[("sharing", "issue", READER.email, "approval"), "status: open"]]


def test_request_access_uses_the_owners_issue_sharing_preference():
    operation, work, issues = issue_service(allowed=False)
    issues.issue.participants.append({"source": f"human:{ROTATION.owner_email}", "name": "Owner"})
    agent = SimpleNamespace(agent_name=ROTATION.agent_name, status="active", owner_email=" OWNER@EXAMPLE.NET ")
    assert operation.request_access(issues.issue, agent, READER.email) == "approval"
    assert operation.discussion.sharing_reads == [("issue", ROTATION.owner_email)]
    assert work.commits == []
