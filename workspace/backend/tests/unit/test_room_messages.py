import asyncio
from dataclasses import replace

import pytest

from app.business.room_approval import ApprovalCandidate, RoomApprovalFacts, RequestReviewer, plan_approval
from app.business.room_messages import PreparedRoomPost, RoomChanges, RoomMessageReceipt, RoomMessages
from app.business.task_progress import TaskProgressState
from tests.unit.test_direct_messages import MemoryMessages, MemoryWork, message


class RoomPorts:
    def __init__(self, work):
        self.work = work
        self.preparations = 0
        self.effects = []
        self.card = None
        self.task = None
        self.resumed = []

    def session_revoked(self, message):
        return False

    def allow_stale_session(self, message):
        return False

    async def prepare(self, request):
        assert not self.work.writes and not self.work.claims
        self.preparations += 1
        post = replace(request, payload={**request.payload, "sender_display_name": "Alice"})
        return PreparedRoomPost(post, RoomChanges(unarchive=True), classify_task=self.task is not None)

    def stage(self, message, changes):
        assert changes.unarchive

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
    messages = MemoryMessages(work)
    ports = RoomPorts(work)
    return RoomMessages(work, messages, ports, ports, ports), work, messages, ports


def test_room_post_prepares_before_the_claim_and_a_retry_reads_the_saved_row(room_posts):
    posts, work, _, ports = room_posts
    request = message(target="channel/room", visibility="channel")
    posted = asyncio.run(posts.post_message(request, key="retry")).message
    work.saved[posted.id] = replace(posted, metadata={"orchestration": {"action": "next"}})
    retry = asyncio.run(posts.post_message(request, key="retry"))

    assert retry == RoomMessageReceipt(work.saved[posted.id])
    assert ports.preparations == 1
    assert work.commits == 1
    assert ports.effects == []
    work.run_effects()
    assert ports.effects == [posted.id]


def test_room_answer_records_the_item_and_stages_its_card_in_the_same_commit(room_posts):
    posts, work, _, ports = room_posts
    reply = message(source="openagents:worker", target="channel/room", visibility="channel")
    reply = replace(reply, metadata={"target_agents": ["reviewer"]})
    ports.card = replace(reply, id="approval", payload={"message_type": "approval"})
    posted = asyncio.run(posts.answer("request", reply)).message

    assert posted.metadata["in_reply_to"] == "request"
    assert work.saved == {ports.card.id: ports.card, posted.id: posted}
    assert work.commits == 1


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
