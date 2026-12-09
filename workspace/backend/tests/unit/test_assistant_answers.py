"""Inbox.answer rules over the private note and owner DM ports."""

import pytest

from app.business.assistant_answers import AnswerId, AssistantAnswers, ConnectorReply, HostedReply
from app.business.assistant_notes import AssistantNote, AssistantNoteRefused
from app.business.conversations import AppendedMessage, Message
from app.business.direct_messages import DirectMessageReceipt
from tests.unit.test_direct_messages import MemoryContext, MemoryDirectMessages, MemoryWork


ROOM = "assistant-note-room"
OWNER = "owner@demo.test"


class AnswerWork(MemoryWork):
    def __init__(self):
        super().__init__()
        self.pending_receipts = {}
        self.receipts = {}
        self.needs_commit = False

    def write(self):
        self.needs_commit = True

    def commit(self):
        assert self.needs_commit
        receipts = dict(self.pending_receipts)
        super().commit()
        self.receipts.update(receipts)

    def rollback(self):
        super().rollback()
        self.needs_commit = False
        self.pending_receipts.clear()


class MemoryAnswerNotes:
    def __init__(self, work, clock):
        self.work = work
        self.clock = clock
        self.attempt = AssistantNote("note-id", ROOM, "pace6-room", "anchor", OWNER, "connector", 1, 100, True)
        self.marked_answered = False
        self.finished = []

    def note(self, room, agent, *, lock=False):
        attempt = self.attempt
        if attempt is None or room != attempt.room or agent != attempt.agent or self.clock[0] >= attempt.expires:
            return None
        return attempt

    def answered(self, note):
        return self.marked_answered or any(message.source == f"openagents:{note.agent}"
                                           and message.target == f"human:{note.owner}"
                                           and message.metadata.get("in_reply_to") == note.id
                                           for message in self.work.saved.values())

    def receipt(self, room, agent, receipt_id):
        return self.work.receipts.get((room, agent, receipt_id))

    def touch(self, note, *, receipt=None):
        if self.clock[0] >= note.expires:
            return False
        if receipt is not None:
            self.marked_answered = True
            if receipt.fingerprint is not None:
                self.work.pending_receipts[note.room, note.agent, receipt.id] = receipt
        self.work.write()
        return True

    def finish(self, note, outcome):
        assert outcome.message.id in self.work.saved
        self.finished.append((outcome.message.id, outcome.failed))
        if self.clock[0] < note.expires:
            if outcome.failed:
                self.attempt = None
            else:
                self.marked_answered = True


class MemoryFiles:
    def recipient_reads(self, email, items):
        return email == OWNER and not items


@pytest.fixture
def inbox():
    work = AnswerWork()
    clock = [10]
    notes = MemoryAnswerNotes(work, clock)
    messages = MemoryDirectMessages(work)
    stage_calls = []

    async def stage_dm(message, item):
        assert work.commits == 0
        stage_calls.append((message.id, message.target, item))
        work.writes[message.id] = message
        if message.payload["content"] == "DM delivered":
            clock[0] = notes.attempt.expires
        return AppendedMessage(message, ())

    answer = AssistantAnswers(work, notes, messages, MemoryContext(), MemoryFiles(), stage_dm, lambda: clock[0])
    return answer, work, notes, clock, stage_calls


def reply(text, *, agent="connector", status=None, kind="chat"):
    metadata = {"status_kind": status} if status is not None else {}
    return Message("reply-id", "ws", "workspace.message.posted", f"openagents:{agent}", f"channel/{ROOM}",
                   10, {"content": text, "message_type": kind}, metadata, "channel")


@pytest.mark.asyncio
@pytest.mark.parametrize(("incoming", "seen", "result_type", "commits", "finish"), [
    pytest.param(HostedReply(reply("Useful answer"), True), False, AppendedMessage, 1, [("reply-id", False)],
                 id="new-answer"),
    pytest.param(ConnectorReply(reply("DM delivered")), False, AppendedMessage, 1, [("reply-id", False)],
                 id="expires-after-staging"),
    pytest.param(HostedReply(reply("[Error] failed", status="error"), False), False, AppendedMessage, 1, [("reply-id", True)],
                 id="runtime-error"),
    pytest.param(HostedReply(reply("Useful answer"), True), True, AnswerId, 0, [], id="already-answered"),
    pytest.param(ConnectorReply(reply("private progress", kind="status")), False, AnswerId, 1, [], id="progress"),
])
async def test_answer_stages_only_a_new_dm_and_finishes_after_commit(inbox, incoming, seen, result_type, commits, finish):
    answer, work, notes, _, staged = inbox
    notes.marked_answered = seen

    result = await answer.answer("connector", ROOM, incoming)

    assert isinstance(result, result_type)
    assert work.commits == commits
    assert notes.finished == finish
    assert staged == ([("reply-id", f"human:{OWNER}", "note-id")] if finish else [])
    assert [message.payload["content"] for message in work.saved.values()] == (
        [incoming.message.payload["content"]] if finish else []
    )
    assert all(message.metadata["in_reply_to"] == "note-id" for message in work.saved.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "first_type", "duplicate_type", "saved_count"), [
    pytest.param("NO_REPLY", AnswerId, AnswerId, 0, id="silent-receipt"),
    pytest.param("private answer", AppendedMessage, DirectMessageReceipt, 1, id="dm-receipt"),
])
async def test_keyed_answer_reuses_the_saved_receipt_after_expiry(inbox, text, first_type, duplicate_type, saved_count):
    answer, work, notes, clock, _ = inbox
    request = ConnectorReply(reply(text))
    original = await answer.answer("connector", ROOM, request, "key")
    clock[0] = notes.attempt.expires

    saved = await answer.answer("connector", ROOM, request, "key")

    assert isinstance(original, first_type)
    assert isinstance(saved, duplicate_type)
    assert (saved.id if isinstance(saved, AnswerId) else saved.message) == (
        original.id if isinstance(original, AnswerId) else original.message
    )
    assert len(work.saved) == saved_count
    assert work.commits == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("agent", "now"), [("connector", 100), ("other", 10)], ids=["expired", "wrong-agent"])
async def test_unkeyed_answer_refuses_the_missing_or_unassigned_note(inbox, agent, now):
    answer, work, _, clock, staged = inbox
    clock[0] = now

    with pytest.raises(AssistantNoteRefused, match="Room no longer exists") as error:
        await answer.answer(agent, ROOM, ConnectorReply(reply("late", agent=agent)))

    assert error.value.status == 410
    assert work.commits == 0 and not staged
