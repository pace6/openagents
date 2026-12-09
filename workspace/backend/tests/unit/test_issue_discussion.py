from types import SimpleNamespace

import pytest

from app.business.issue_discussion import (
    RESULT_NOT_FOUND, WORK_FAILED, CommentDraft, FileView, IssueCopyCollision, KnowledgeView,
    ParticipantEntry, ParticipantFact, RequestRight,
    effective_roster, issue_followers, mentioned_issue_agents, request_access_from_facts,
)
from app.business.access import Principal
from app.business.issues import IssueAuthor, IssueFileFact, IssueKnowledgeFact, IssueRejected


from tests.fakes.issues import ALICE, BETA, BOT, READER, ROTATION, File, MemoryAttachments, issue_service, room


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


@pytest.mark.parametrize(("text", "author"), [
    ("Ordinary discussion", ALICE),
    ("Email agent-alpha@example.com or help@agent-alpha.test.", ALICE),
    ("@agent-alpha-longer investigate", ALICE),
    ("`@agent-alpha` is a handle", ALICE),
    ("Examples use `@agent-alpha` as a handle.", ALICE),
    ("```text\n@agent-alpha\n```", ALICE),
    ("> @agent-alpha quoted request", ALICE),
    ("Here are my findings.", BOT),
    ("@agent-alpha investigate", IssueAuthor("openagents:agent-beta", "Beta")),
])
def test_passive_comments_keep_the_author_and_text_without_starting_work(text, author):
    operation, work, issues = issue_service()
    receipt = operation.comment("issue", author, READER, CommentDraft(text))
    assert receipt.comment["content"] == text
    assert (receipt.channel, receipt.dispatch_error, receipt.wake) == (None, None, None)
    assert operation.discussion.appended == [(author, text, [], None)]
    assert work.commits == [["comment", "activity"] if author.source.startswith("human:") else ["comment"]]
    assert issues.issue.status == "open" and issues.room_links["issue"] == [] and operation.rooms.posts == []


def test_bot_comment_stages_activity_for_the_issues_people(monkeypatch):
    operation, work, issues = issue_service()
    issues.issue.assignee = ALICE.source
    text = "\u0e15\u0e23\u0e27\u0e08\u0e41\u0e25\u0e49\u0e27 \u0e22\u0e2d\u0e14\u0e15\u0e01\u0e40\u0e1e\u0e23\u0e32\u0e30 Shopee \u0e1b\u0e34\u0e14\u0e23\u0e49\u0e32\u0e19 @agent-alpha"
    recipients = []
    stage = operation.signals.activity

    def activity(issue, author, content, action):
        recipients.append(issue_followers(issue))
        stage(issue, author, content, action)

    monkeypatch.setattr(operation.signals, "activity", activity)
    operation.bot_comment("#12", "agent-alpha", text)

    assert recipients == [{ALICE.source.removeprefix("human:")}]
    assert operation.signals.activities == [("issue", BOT, text, "commented on")]
    assert work.commits == [["comment", "activity"]]


def test_only_agents_on_the_roster_start_work_and_closed_issues_refuse_the_request():
    operation, work, issues = issue_service()
    passive = operation.comment("issue", ALICE, READER, CommentDraft("@agent-beta investigate"))
    assert passive.channel is None and passive.wake is None
    issues.issue.status = "closed"
    with pytest.raises(IssueRejected, match="Reopen the issue before asking an agent to work") as refusal:
        operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha investigate"))
    assert refusal.value.reason == "conflict"
    assert work.commits == [["comment", "activity"]] and work.rollbacks == [[]]
    assert operation.rooms.posts == []


@pytest.mark.parametrize("status", ["active", "deleted"])
def test_link_existing_issue_room_does_not_start_agent_work(status):
    operation, work, issues = issue_service()
    channel = room("existing-work", status=status)
    issues.room_catalog[channel.name] = channel
    operation.room_access.viewable_rooms.add((READER, channel.name))

    if status == "deleted":
        # A deleted room counts as missing, even for a reader who may see it.
        with pytest.raises(IssueRejected, match="Thread not found"):
            operation.link_room("issue", READER, channel.name)
        assert issues.room_links["issue"] == [] and work.commits == []
        return
    operation.link_room("issue", READER, channel.name)
    operation.link_room("issue", READER, channel.name)

    assert issues.room_links["issue"] == [channel]
    assert operation.rooms.posts == []
    assert work.commits == [["issue link"], []]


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


def test_hidden_work_and_unreadable_attachments_do_not_enter_readback():
    operation, _, issues = issue_service()
    private = issues.room_catalog["private"] = room("private", visibility="private")
    issues.room_links["issue"] = [room("public"), private]
    operation.approvals.approval_rows.update(public=["public"], private=["private"])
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


@pytest.mark.parametrize("content", ["@agent-alpha check this"])
def test_new_work_commits_comment_room_link_post_and_status_separately(content):
    operation, work, issues = issue_service()
    issues.issue.kanban_position = 1024
    result = operation.comment("issue", ALICE, READER, CommentDraft(content))
    assert result.dispatch_error is None
    assert result.channel == "issue-work-new" and result.wake.target == "channel/issue-work-new"
    assert result.comment["content"] == content
    assert (issues.issue.status, issues.issue.assignee) == ("in_progress", None)
    assert issues.issue.kanban_position is None
    assert operation.rooms.posts[0][1].agents == ("agent-alpha",)
    assert work.commits == [["comment", "activity"], ["room creation"], ["issue link"], ["kickoff"],
                            ["status: in_progress"]]


def test_failed_kickoff_does_not_undo_comment_room_or_link():
    operation, work, issues = issue_service(failure=True)
    issues.issue.kanban_position = 42
    result = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert result.dispatch_error == WORK_FAILED and result.wake is None
    assert result.comment["content"] == "@agent-alpha check this"
    assert (issues.issue.status, issues.issue.kanban_position) == ("open", 42)
    assert work.commits == [["comment", "activity"], ["room creation"], ["issue link"]]
    assert work.rollbacks == [["kickoff"]]


def test_failed_creation_keeps_the_saved_comment_and_does_not_start_work():
    operation, work, issues = issue_service(failure="room")
    receipt = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert receipt.comment["content"] == "@agent-alpha check this"
    assert (receipt.dispatch_error, receipt.channel, receipt.wake) == (WORK_FAILED, None, None)
    assert issues.issue.status == "open" and issues.room_links["issue"] == []
    assert work.commits == [["comment", "activity"]] and work.rollbacks == [[]]


def test_failed_continuation_keeps_only_the_new_comment():
    """A failed continuation preserves the existing link and commits only the comment."""
    operation, work, issues = issue_service(failure=True)
    issues.room_links["issue"] = [room("existing-work")]
    content = "@agent-alpha Please investigate"

    receipt = operation.comment("issue", ALICE, READER, CommentDraft(content))

    assert receipt.comment["content"] == content
    assert receipt.dispatch_error == (
        "Your comment was saved, but the agent request could not be delivered. "
        "Check the linked work before trying again."
    )
    assert receipt.channel is None and receipt.wake is None
    assert issues.issue.status == "open"
    assert [linked.name for linked in issues.room_links["issue"]] == ["existing-work"]
    assert work.commits == [["comment", "activity"]]


def test_continuation_omits_room_and_link_commits():
    operation, work, issues = issue_service()
    private = issues.room_catalog["private"] = room("private", visibility="private")
    issues.room_links["issue"] = [room("existing-work"), private]
    result = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert result.channel == "existing-work"
    assert result.wake.payload["content"] == "@agent-alpha check this"
    assert work.commits == [["comment", "activity"], ["kickoff"], ["status: in_progress"]]


@pytest.mark.parametrize("reply, destination", [
    pytest.param(None, "issue-work-recent", id="latest"),
    pytest.param("older-answer", "issue-work-old", id="referenced"),
])
def test_continuation_selects_the_requested_or_latest_room(reply, destination):
    """Continuations pick the visible room by reference or recency and ignore a quoted agent."""
    operation, _, issues = issue_service()
    old, recent = room("issue-work-old"), room("issue-work-recent")
    old.last_event_at, recent.last_event_at = 100, 10**13
    issues.room_links["issue"] = [old, recent]
    issues.issue.participants.append({"source": "openagents:agent-beta", "name": "Beta"})
    operation.messages.messages["older-answer"] = SimpleNamespace(
        id="older-answer", network_id="workspace", target="channel/issue-work-old", source="openagents:agent-alpha",
        type="workspace.message.posted", payload={"content": "Earlier work", "message_type": "chat"},
    )
    content = "@agent-alpha review\n\n> @agent-beta shared `an example`"

    receipt = operation.comment("issue", ALICE, READER, CommentDraft(content, reply_to_event_id=reply))

    assert receipt.channel == destination
    (posted,) = operation.rooms.posts
    assert (posted[0], posted[1].agents, posted[2]) == (destination, ("agent-alpha",), content)
    assert issues.room_links["issue"] == [old, recent]


def test_issue_kickoff_uses_roster_order_for_reverse_mentions():
    """The kickoff text and selected recipients use roster order for this new request."""
    operation, _, issues = issue_service()
    issues.issue.participants.append({"source": "openagents:agent-beta", "name": "Beta"})
    content = "@agent-beta @agent-alpha please review"

    operation.comment("issue", ALICE, READER, CommentDraft(content))

    (posted,) = operation.rooms.posts
    assert posted[1].agents == ("agent-alpha", "agent-beta")
    assert posted[2].startswith(f"@agent-alpha @agent-beta\n\nRequested work: {content}\n\n")


def test_issue_continuation_keeps_the_denial_warning_and_advances_for_the_allowed_agent(monkeypatch):
    """The permitted agent keeps the continuation while the other owner's warning survives."""
    operation, _, issues = issue_service()
    linked = room("issue-work-existing")
    linked.participants = [ROTATION, BETA]
    issues.room_links["issue"] = [linked]
    monkeypatch.setattr(operation.access, "can_request",
                        lambda agent, _: RequestRight(False, agent.agent_name == "agent-alpha"))
    monkeypatch.setattr(operation.access, "owner_name", lambda _: "Owner")
    content = "Please ask @agent-alpha+ops and @agent-beta"

    receipt = operation.comment("issue", ALICE, READER, CommentDraft(content))

    assert receipt.channel == linked.name
    assert receipt.dispatch_error == (
        "Your comment was posted, but agent-beta wasn’t asked to work. "
        "Ask Owner to enable sharing or require approval in this issue’s Details."
    )
    assert receipt.comment["content"] == content and issues.issue.status == "in_progress"
    (posted,) = operation.rooms.posts
    assert (posted[0], posted[1].agents, posted[2]) == (linked.name, ("agent-alpha",), content)


@pytest.mark.parametrize("content, targets", [
    pytest.param("Please ask @agent-beta+ops", ("agent-beta",), id="suffix"),
    pytest.param("請@agent-beta", (), id="cjk"),
])
def test_fresh_issue_tag_uses_only_the_originally_recognized_mentions(content, targets):
    """An Issue tag accepts the suffix form but neither routes nor wakes on the CJK prefix."""
    operation, work, issues = issue_service()
    issues.issue.participants = [{"source": "openagents:agent-beta", "name": "Beta"}]

    receipt = operation.comment("issue", ALICE, READER, CommentDraft(content))

    if targets:
        assert receipt.channel and operation.rooms.posts[0][1].agents == targets
    else:
        assert receipt.channel is None and receipt.wake is None
        assert receipt.comment["content"] == content
        assert work.commits == [["comment", "activity"]]


@pytest.mark.parametrize("case", ["unlinked", "human", "status", "missing"])
def test_copy_refuses_unlinked_or_nonchat_results(case):
    operation, work, issues = issue_service()
    if case != "unlinked":
        issues.room_links["issue"] = [room("existing-work")]
    if case == "human":
        operation.messages.messages["event"].source = ALICE.source
    elif case == "status":
        operation.messages.messages["event"].payload["message_type"] = "status"
    with pytest.raises(IssueRejected) as refusal:
        operation.copy_linked_result("issue", ALICE, READER, "missing" if case == "missing" else "event", CommentDraft(""))
    assert (refusal.value.reason, str(refusal.value)) == ("missing", RESULT_NOT_FOUND)
    assert work.commits == [] and operation.discussion.appended == []


@pytest.mark.parametrize("reason, error, message", [
    ("missing", "missing", RESULT_NOT_FOUND),
    ("unlinked", "missing", RESULT_NOT_FOUND),
    ("thinking", "missing", RESULT_NOT_FOUND),
    ("archived", "conflict", "This thread cannot receive replies"),
    ("other-agent", "invalid", "Mention an agent in the thread you are replying to"),
    ("bot-author", "invalid", "Only human comments can reply to agent work"),
])
def test_invalid_issue_reply_has_no_comment_or_dispatch(reason, error, message):
    operation, work, issues = issue_service()
    linked = room("existing-work")
    if reason != "unlinked":
        issues.room_links["issue"] = [linked]
    if reason == "thinking":
        operation.messages.messages["event"].payload["message_type"] = "thinking"
    if reason == "archived":
        linked.status = "archived"
    if reason == "other-agent":
        issues.issue.participants.append({"source": "openagents:agent-beta", "name": "Beta"})
    author = BOT if reason == "bot-author" else ALICE
    content = "@agent-beta hi" if reason == "other-agent" else "@agent-alpha hi"
    reference = "missing" if reason == "missing" else "event"

    with pytest.raises(IssueRejected) as refusal:
        operation.comment("issue", author, READER, CommentDraft(content, reply_to_event_id=reference))

    assert (refusal.value.reason, str(refusal.value)) == (error, message)
    assert operation.discussion.appended == [] and operation.rooms.posts == []
    assert work.commits == []


def test_kickoff_keeps_issue_and_comment_context_and_excludes_private_room_posts():
    operation, work, issues = issue_service()
    operation.attachments = MemoryAttachments()
    operation.attachments.entries["request"] = IssueKnowledgeFact("request", True, True)
    operation.discussion.knowledge = {
        "request": KnowledgeView("request", "Runtime guide @agent-beta", "runtime-guide"),
        "issue-guide": KnowledgeView("issue-guide", "Issue guide", "issue-guide"),
    }
    evidence = FileView("evidence", "evidence.txt", "text/plain", 5)
    operation.attachments.records["evidence"] = IssueFileFact(File("evidence", "private"), True, True)
    operation.attachments.shareable.add("evidence")
    issue_file = FileView("existing-file", "manual.txt", "text/plain", 10)
    operation.discussion.files.update({"evidence": evidence, "existing-file": issue_file})
    issues.issue.file_ids = ["existing-file"]
    issues.issue.knowledge_ids = ["issue-guide"]
    issues.issue.description = "Earlier context mentions @agent-beta"
    public, private = room("public"), room("private", visibility="private")
    public.participants = private.participants = [BETA]
    ordinary_chat = room("shipping-chat", is_channel=True)
    ordinary_chat.participants = [BETA]
    issues.room_links["issue"] = [public, private, ordinary_chat]
    issues.room_catalog[private.name] = private
    operation.room_access.viewable_rooms.add((READER, private.name))
    detail = operation.read_discussion("issue", READER)
    assert any(comment["source_event_id"] == f"reply-{private.id}" and comment["content"] == "private"
               for comment in detail.comments)
    issues.add_comment(issues.issue, ALICE, "@agent-beta Investigate the cause", "comment", [], None)
    receipt = operation.comment("issue", ALICE, READER, CommentDraft(
        "@agent-alpha investigate", file_ids=("evidence",), knowledge_ids=("request", "request"),
    ))
    assert receipt.channel == "issue-work-new" and receipt.dispatch_error is None
    assert receipt.comment["content"].count("@knowledge:runtime-guide") == 1
    (_, request, content, files), = operation.rooms.posts
    assert request.agents == ("agent-alpha",)
    assert "Earlier context mentions @agent-beta" in content and "@knowledge:issue-guide" in content
    assert "@knowledge:runtime-guide" in content and "openagents:agent-alpha): public" in content
    assert content.count("@agent-beta Investigate the cause") == 1
    assert content.count("openagents:agent-alpha): public") == 1
    assert "openagents:agent-alpha): private" not in content and "shipping-chat" not in content
    assert files == [issue_file, evidence]
    assert issues.issue.knowledge_ids == ["issue-guide"] and issues.issue.assignee is None
    assert operation.attachments.promoted == ["evidence"] and work.committed == 5


def test_kickoff_inherits_issue_files_when_the_comment_has_none():
    operation, _, issues = issue_service()
    source = FileView("guide", "guide.pdf", "application/pdf", 46)
    issues.issue.file_ids = [source.file_id]
    operation.discussion.files[source.file_id] = source
    operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha review the guide"))
    assert operation.rooms.posts[0][3] == [source]


def test_only_direct_mentions_of_roster_agents_receive_kickoff():
    operation, _, issues = issue_service()
    issues.issue.description = "@agent-beta is mentioned in background context"
    issues.issue.participants.append({"source": "openagents:agent-beta", "name": "Beta"})
    issues.agents["agent-gamma"] = SimpleNamespace(agent_name="agent-gamma", status="active", owner_email=None)
    operation.comment("issue", ALICE, READER, CommentDraft("Please investigate @agent-alpha. Ask @agent-gamma later."))
    _, request, content, _ = operation.rooms.posts[0]
    assert request.agents == ("agent-alpha",)
    assert "@agent-beta is mentioned in background context" in content


@pytest.mark.parametrize(("kind", "availability"), [
    ("knowledge", "private"), ("knowledge", "foreign"), ("knowledge", "missing"), ("knowledge", "deleted"),
    ("file", "private"), ("file", "foreign"),
])
def test_comment_checks_attachment_access_before_saving_or_dispatching(kind, availability):
    operation, work, _ = issue_service()
    operation.attachments = MemoryAttachments()
    if availability in {"private", "deleted"}:
        active = availability == "private"
        operation.attachments.entries["unavailable"] = IssueKnowledgeFact("unavailable", active, False)
        operation.attachments.records["unavailable"] = IssueFileFact(File("unavailable", "private"), active, False)
    field = "file_ids" if kind == "file" else "knowledge_ids"
    draft = CommentDraft("@agent-alpha investigate", **{field: ("unavailable",)})
    with pytest.raises(IssueRejected, match=f"Selected {kind} is unavailable") as refusal:
        operation.comment("issue", ALICE, READER, draft)
    assert refusal.value.reason == "missing"
    assert work.commits == [] and work.rollbacks == [[]]
    assert operation.rooms.posts == [] and operation.discussion.appended == [] and operation.attachments.promoted == []


def test_request_refusal_keeps_the_comment_and_does_not_start_work():
    operation, work, _ = issue_service(allowed=False)
    result = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha check this"))
    assert "agent-alpha wasn’t asked to work. Ask The agent owner" in result.dispatch_error
    assert result.channel is None and result.wake is None
    assert work.commits == [["comment", "activity"]]
    assert operation.access.commits_before_request_check == [1]


def test_comment_checks_issue_sharing_again_after_a_concurrent_revocation(monkeypatch):
    operation, work, issues = issue_service(allowed=False)
    owner = ROTATION.owner_email
    issues.issue.participants.append({"source": f"human:{owner}", "name": "Owner"})
    operation.discussion.sharing_modes[owner] = "yes"
    monkeypatch.setattr(operation.access, "owner_name", lambda email: "Owner" if email == owner else None)
    assert operation.request_access(issues.issue, ROTATION, READER.email) == "yes"
    commit = work.commit

    def revoke_after_comment():
        commit()
        assert work.commits == [["comment", "activity"]]
        operation.discussion.sharing_modes[owner] = "no"

    monkeypatch.setattr(work, "commit", revoke_after_comment)
    content = "@agent-alpha Is this reproducible?"
    receipt = operation.comment("issue", ALICE, READER, CommentDraft(content))

    assert operation.access.commits_before_request_check == [0, 1]
    assert receipt.comment["content"] == content
    assert receipt.channel is None and receipt.wake is None
    assert receipt.dispatch_error == (
        "Your comment was posted, but agent-alpha wasn’t asked to work. "
        "Ask Owner to enable sharing or require approval in this issue’s Details."
    )
    assert issues.issue.status == "open" and not issues.room_links["issue"]
    assert work.commits == [["comment", "activity"]] and operation.rooms.posts == []
    assert operation.discussion.sharing_reads == [("issue", owner), ("issue", owner)]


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
    receipt = operation.comment("issue", ALICE, Principal("machine"),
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
    assert [linked.name for linked in issues.room_links["issue"]] == (["issue-work-new"] if prior_commits else [])
    assert operation.rooms.commits_before_authorization == checks


def test_copy_returns_a_stored_receipt_and_releases_the_issue_lock(monkeypatch):
    operation, work, issues = issue_service()
    issues.room_links["issue"] = [room("existing-work")]
    stored = {"id": "copied", "source_event_id": "event"}
    operation.discussion.copies[("issue", "event")] = stored
    copied = operation.discussion.copied

    def read_receipt_under_lock(issue_id, event_id):
        assert issues.calls == [("issue", "12")]
        return copied(issue_id, event_id)

    monkeypatch.setattr(operation.discussion, "copied", read_receipt_under_lock)
    receipt = operation.copy_linked_result("12", ALICE, READER, "event", CommentDraft("", file_ids=("bad",)))
    assert receipt.comment == stored
    assert work.rollbacks == [[]] and work.commits == []
    assert operation.discussion.copy_lookups == [("issue", "event")]


@pytest.mark.parametrize("winner_exists", [True, False], ids=["found-by-route-key", "numeric-route-miss"])
def test_copy_collision_uses_the_submitted_route_key(winner_exists):
    operation, work, issues = issue_service()
    issues.room_links["issue"] = [room("existing-work")]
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


@pytest.mark.parametrize(("invalid", "reason"), [
    (ParticipantEntry("agent", "yumi"), "forbidden"),
    (ParticipantEntry("agent", "absent"), "invalid"),
])
def test_participant_refusal_saves_none_of_the_entries(invalid, reason):
    operation, work, issues = issue_service()
    previous = issues.issue.participants[:]
    entries = [ParticipantEntry("human", ALICE.source.removeprefix("human:")), invalid]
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


def test_adding_a_person_and_agent_twice_does_not_duplicate_the_roster_or_start_work():
    operation, work, issues = issue_service()
    issues.issue.participants = []
    operation.access.participants[("agent", "agent-alpha")] = ParticipantFact(BOT.name)
    operation.access.participants[("human", "reader@example.net")] = ParticipantFact("Reader")
    ben = IssueAuthor("human:ben@example.net", "Ben")
    contents = [ParticipantEntry("human", "READER@example.net"),
                ParticipantEntry("agent", "agent-alpha")]
    expected = [{"source": "human:reader@example.net", "name": "Reader"}, {"source": BOT.source, "name": BOT.name}]
    for _ in range(2):
        assert operation.add_participants("issue", ben, contents) == expected
    assert issues.issue.participants == expected
    assert {entry["source"] for entry in operation.read_discussion("issue", READER).participants} == {
        ALICE.source, "human:reader@example.net", BOT.source,
    }
    assert issues.issue.status == "open" and issues.room_links["issue"] == [] and operation.rooms.posts == []
    assert all(not isinstance(effect, tuple) or effect[1] == set() for effect in work.commits[-1])


def test_remove_agent_persists_the_tombstone():
    operation, work, issues = issue_service()
    operation.remove_agent("issue", ParticipantEntry("agent", " agent-alpha "))
    assert issues.saved_rosters == [[{"source": BOT.source, "name": "agent-alpha", "removed": True}]]
    assert work.commits == [["activity time", "status: open"]]


def test_tombstone_blocks_an_inferred_agent_until_it_is_added_again():
    operation, work, issues = issue_service()
    linked = room("existing-work")
    issues.room_links["issue"] = [linked]
    issues.issue.participants = []
    operation.access.participants[("agent", "agent-alpha")] = ParticipantFact(BOT.name)
    participants = operation.read_discussion("issue", READER).participants
    assert next(entry for entry in participants if entry["source"] == BOT.source)["request_access"] == "yes"

    entry = ParticipantEntry("agent", "agent-alpha")
    operation.remove_agent("issue", entry)
    read = operation.read_discussion("issue", READER)
    assert read.rooms == [linked] and BOT.source not in {person["source"] for person in read.participants}
    passive = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha Follow up"))
    assert passive.channel is None and passive.wake is None and passive.dispatch_error is None
    assert work.commits[-1] == ["comment", "activity"] and operation.rooms.posts == []
    assert issues.issue.participants == [{"source": BOT.source, "name": "agent-alpha", "removed": True}]

    operation.add_participants("issue", ALICE, [entry])
    active = operation.comment("issue", ALICE, READER, CommentDraft("@agent-alpha Follow up"))
    assert active.channel == linked.name and active.wake is not None
    assert issues.room_links["issue"] == [linked]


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
