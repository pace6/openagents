import asyncio
from dataclasses import replace

import pytest

from app.business.conversations import ApprovedTarget
from app.business.message_delivery import DeliveryConflict
from app.business.room_approval import ApprovalCandidate, RoomApprovalFacts, RequestReviewer, plan_approval
from app.business.room_messages import (
    PreparedRoomPost, RecordedNotice, RoomAddress, RoomChanges, RoomMessageReceipt, RoomMessageRejected,
    RoomMessages, RoomPostMessage, RoutingAssignment,
)
from app.business.task_progress import TaskProgressState
from tests.unit.shared_facts import MemoryRooms
from tests.unit.test_direct_messages import MemoryDirectMessages, MemoryWork, message as direct_message


def message(*, target="channel/room", **changes):
    return RoomPostMessage(**vars(direct_message(target=RoomAddress(target), **changes)))


class RoomPorts:
    def __init__(self, work):
        self.work = work
        self.preparations = 0
        self.effects = []
        self.card = None
        self.task = None
        self.resumed = []
        self.staged = []
        self.revoked = False

    def session_revoked(self, message):
        return self.revoked

    def allow_stale_session(self, message):
        return False

    async def prepare(self, request, *, mention_rule=None):
        assert not self.work.writes and not self.work.claims
        self.preparations += 1
        post = replace(request, payload={**request.payload, "sender_display_name": "Alice"})
        return PreparedRoomPost(post, RoomChanges(unarchive=True), classify_task=self.task is not None)

    def stage(self, message, changes):
        self.staged.append(changes)

    def task_state(self, message):
        return self.task

    def resume_task(self, task):
        self.resumed.append(task.id)

    def approval_facts(self, message, targets):
        candidates = (ApprovalCandidate("reviewer", "Reviewer", "owner@example.test", None, None),) if self.card else ()
        return RoomApprovalFacts(candidates=candidates)

    async def stage_approval(self, message, approval, append, after_commit):
        if approval.reviewers:
            assert approval.reviewers[0].email == "owner@example.test"
            append(self.card)

    def stamp_instructions(self, message):
        pass

    def after_save(self, posted, plan):
        def notify():
            assert posted.message.id in self.work.saved
            self.effects.append(posted.message.id)
        return (notify,)


@pytest.fixture
def room_posts():
    work = MemoryWork()
    messages = MemoryDirectMessages(work)
    ports = RoomPorts(work)
    return RoomMessages(work, messages, ports, ports, ports, MemoryRooms()), work, messages, ports


@pytest.mark.parametrize("revoked", [False, True], ids=["current-session", "revoked-session"])
def test_room_post_prepares_before_the_claim_and_a_retry_reads_the_saved_row(room_posts, revoked):
    posts, work, messages, ports = room_posts
    handoff = {"from": "agent-alpha", "to": "agent-beta", "request": "please deploy the eval model",
               "context": "model id m-42, cluster staging", "output": "artifacts uploaded to /files/eval.tgz",
               "next_owner": "agent-beta"}
    request = message(target="channel/room", visibility="channel")
    request = replace(request, payload={**request.payload, "handoff": handoff})
    if revoked:
        request = replace(request, source="openagents:agent-alpha", metadata={"session_id": "old-session"})
    posted = asyncio.run(posts.post_message(request, key="retry")).message
    assert work.saved[posted.id].payload["handoff"] == handoff
    work.saved[posted.id] = replace(posted, metadata={**posted.metadata, "orchestration": {"action": "next"}})
    ports.revoked = revoked
    if revoked:
        messages.receipt_reads.clear()
        with pytest.raises(RoomMessageRejected, match="session_revoked"):
            asyncio.run(posts.post_message(request, key="retry"))
        assert messages.receipt_reads == []
    else:
        assert asyncio.run(posts.post_message(request, key="retry")) == RoomMessageReceipt(work.saved[posted.id])
    assert ports.preparations == 1
    assert ports.staged == [RoomChanges(unarchive=True)]
    assert work.commits == 1
    assert ports.effects == []
    work.run_effects()
    assert ports.effects == [posted.id]


@pytest.mark.parametrize(("key", "changes", "result"), [
    pytest.param("retry", {"payload": {"content": "different"}}, "conflict", id="different-payload"),
    pytest.param("retry", {"target": RoomAddress("channel/another-channel")}, "conflict", id="different-target"),
    pytest.param("retry", {"source": "openagents:agent-beta"}, "new", id="different-sender"),
    pytest.param("retry", {"metadata": {"session_id": "new-session"}}, "receipt", id="new-session"),
    pytest.param(None, {}, "new", id="unkeyed"),
])
def test_room_delivery_key_names_one_message_per_sender(room_posts, key, changes, result):
    posts, work, _, _ = room_posts
    metadata = {"session_id": "old-session"} if "metadata" in changes else {}
    request = message(id="first-attempt", source="openagents:agent-alpha", visibility="channel", metadata=metadata)
    first = asyncio.run(posts.post_message(request, key=key)).message
    retry = replace(request, id="second-attempt", **changes)

    if result == "conflict":
        with pytest.raises(DeliveryConflict, match="Idempotency key already used for a different message"):
            asyncio.run(posts.post_message(retry, key=key))
        assert list(work.saved) == [first.id]
    elif result == "receipt":
        assert asyncio.run(posts.post_message(retry, key=key)) == RoomMessageReceipt(first)
    else:
        second = asyncio.run(posts.post_message(retry, key=key)).message
        assert first.id != second.id


def test_room_answer_records_the_item_and_stages_its_card_in_the_same_commit(room_posts):
    posts, work, _, ports = room_posts
    reply = message(source="openagents:worker", target="channel/room", visibility="channel")
    reply = replace(reply, metadata={"target_agents": ["reviewer"]})
    ports.card = replace(reply, id="approval", payload={"message_type": "approval"})
    posted = asyncio.run(posts.answer("request", reply)).message

    assert posted.metadata["in_reply_to"] == "request"
    assert work.saved == {ports.card.id: ports.card, posted.id: posted}
    assert work.commits == 1


@pytest.mark.parametrize("pinned,expects_card", [
    (RoutingAssignment(("reviewer",)), True),
    (ApprovedTarget("reviewer"), False),
])
def test_trusted_room_post_is_staged_with_the_parents_approval_and_commit(room_posts, pinned, expects_card):
    posts, work, _, ports = room_posts
    request = replace(message(target="channel/room"), metadata={"thread_agent_instructions": {"spoofed": ""}})
    ports.card = replace(request, id="approval", payload={"message_type": "approval"})

    posted = asyncio.run(posts.stage_message(request, pinned)).message

    assert ports.preparations == 0
    assert work.commits == 0
    assert (ports.card.id in work.writes) is expects_card
    assert posted.metadata == {"target_agents": ["reviewer"]}
    assert posted.id not in work.saved
    assert ports.effects == []
    work.commit()
    work.run_effects()
    assert ports.effects == [posted.id]


def test_recorded_notice_is_stored_without_routing_or_effects(room_posts):
    posts, work, _, ports = room_posts
    notice = replace(message(source="system:share", target="channel/jam"), timestamp=123,
                     metadata={"target_agents": ["__no_response__"]})
    result = asyncio.run(posts.stage_message(
        notice, RecordedNotice(), stage_parent=lambda: pytest.fail("a recorded notice has no parent charge"),
    ))

    assert result.message == notice
    assert ports.preparations == 0
    assert ports.staged == []
    assert work.writes == {notice.id: notice}
    assert not work.commits and not work.pending_effects


def test_stage_parent_runs_after_preparation_and_before_room_writes(room_posts):
    posts, work, _, ports = room_posts
    request = message()
    calls = []

    def stage_parent():
        assert ports.preparations == 1
        assert not ports.staged and not work.writes and not work.pending_effects
        calls.append(request.id)

    posted = asyncio.run(posts.stage_message(request, stage_parent=stage_parent)).message

    assert calls == [request.id]
    assert work.writes == {posted.id: posted}
    assert len(ports.staged) == 1 and work.commits == 0


def test_rejected_preparation_does_not_run_stage_parent():
    class RefusedRoom(RoomPorts):
        async def prepare(self, request, *, mention_rule=None):
            raise RoomMessageRejected("private_thread")

    work = MemoryWork()
    ports = RefusedRoom(work)
    posts = RoomMessages(work, MemoryDirectMessages(work), ports, ports, ports, MemoryRooms())

    with pytest.raises(RoomMessageRejected, match="private_thread"):
        asyncio.run(posts.stage_message(message(), stage_parent=lambda: pytest.fail("parent charged a rejected post")))

    assert not ports.staged and not work.writes and not work.pending_effects


def test_stage_parent_failure_leaves_post_card_and_effects_unstaged(room_posts):
    posts, work, _, ports = room_posts
    request = message(metadata={"target_agents": ["reviewer"]})
    ports.card = replace(request, id="approval", payload={"message_type": "approval"})

    def stage_parent():
        raise ValueError("delivery key conflicts with an existing post")

    with pytest.raises(ValueError, match="delivery key conflicts"):
        asyncio.run(posts.stage_message(request, stage_parent=stage_parent))

    assert ports.preparations == 1
    assert not ports.staged and not work.writes and not work.saved
    assert not work.pending_effects and not work.committed_effects and work.commits == 0


def test_room_commit_failure_discards_the_message_card_and_effects(room_posts):
    posts, work, _, ports = room_posts
    request = message(target="channel/room", visibility="channel")
    request = replace(request, metadata={"target_agents": ["reviewer"]})
    ports.card = replace(request, id="approval", payload={"message_type": "approval"})
    work.fail_commit = True

    with pytest.raises(RuntimeError, match="commit failed"):
        asyncio.run(posts.post_message(request))

    assert work.saved == work.writes == {}
    assert work.committed_effects == work.pending_effects == ports.effects == []


@pytest.mark.parametrize(("source", "status", "pending", "resumed"), [
    ("human:alice", "need_input", False, ["task"]),
    ("human:alice", "need_input", True, []),
    ("human:alice", "in_progress", False, []),
    ("openagents:worker", "need_input", False, []),
])
def test_room_post_decides_when_a_human_reply_resumes_a_task(room_posts, source, status, pending, resumed):
    posts, _, _, ports = room_posts
    ports.task = TaskProgressState("task", status, "worker", pending)
    request = message(source=source, target="channel/task:one", visibility="channel")

    asyncio.run(posts.post_message(request))

    assert ports.resumed == resumed


def test_approval_keeps_target_order_and_only_notices_new_denials():
    request = replace(message(), metadata={"blocked_agents": ["seen"]})
    facts = RoomApprovalFacts(issue_work=True, candidates=(
        ApprovalCandidate("reviewer", "Reviewer", "global@example.test", "owner@example.test", "approval"),
        ApprovalCandidate("seen", "Seen", None, None, "no"),
        ApprovalCandidate("new-denial", "New denial", None, None, "no"),
    ))

    planned = plan_approval(request, ["writer", "seen", "reviewer", "new-denial"], facts)

    assert planned.targets == ("writer", "reviewer")
    assert planned.reviewers == (RequestReviewer("reviewer", "Reviewer", "owner@example.test", "issue_agent_request"),)
    assert planned.denied == ("new-denial",)
