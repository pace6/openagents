"""Recall through its driving operation and memory ports."""

from dataclasses import replace

import pytest

from app.business.access import Principal
from app.business.conversations import Message
from app.business.message_recall import MessageRecall, RecallRefused
from app.business.message_withdrawal import MessageWithdrawals
from tests.unit.shared_facts import MemoryAccess, MemoryMessages, MemoryRooms
from tests.unit.test_direct_messages import MemoryWork
from tests.unit.test_room_lifecycle import room_value


ANN = Principal("human", email="ann@acme.test")
BEN = Principal("human", email="ben@acme.test")


class MemoryRecallMessages(MemoryMessages):
    def __init__(self, work, messages):
        super().__init__(messages)
        work.saved = self.messages
        self.work = work

    def citing(self, message_id):
        return tuple(message for message in self.messages.values()
                     if ((message.metadata or {}).get("reply_to") or {}).get("message_id") == message_id)

    def rewrite(self, messages):
        self.work.writes.update((message.id, message) for message in messages)

    def append_history(self, message):
        self.work.writes[message.id] = message


class MemoryRecallFacts:
    def __init__(self, started=()):
        self.started = set(started)

    def work_started(self, message_id):
        return message_id in self.started


def original_message():
    return Message("original", "workspace", "workspace.message.posted", "human:ann@acme.test", "channel/room", 1,
                   {"content": "Original words", "attachments": [{"filename": "file.txt"}]},
                   {"target_agents": ["__no_response__"], "routing_choice": {"status": "pending"}}, "channel")


def operation(original, *replies, work_started=False):
    work = MemoryWork()
    room = room_value(visibility="private")
    access = MemoryAccess()
    access.viewable_rooms.update((viewer, room.name) for viewer in (ANN, BEN))
    messages = MemoryRecallMessages(work, (original, *replies))
    published = []
    recall = MessageRecall(work, messages, MemoryRooms((room,)), access,
                           MemoryRecallFacts((original.id,) if work_started else ()),
                           MessageWithdrawals(work, messages, published.append), lambda: 10)
    return recall, work, published


def test_recall_redacts_the_message_and_its_citations_and_posts_one_notice():
    original = original_message()
    quote = {"message_id": original.id, "content": original.payload["content"]}
    reply = Message("reply", "workspace", original.type, "human:ben@acme.test", original.target, 2,
                    {"content": "reply"}, {"reply_to": quote}, "channel")
    recall, work, published = operation(original, reply)

    result = recall.recall_message(ANN, original.id)
    assert result.message_id == original.id
    assert recall.recall_message(ANN, original.id) == result
    stored = work.saved[original.id]
    assert stored.payload["content"] == "" and "attachments" not in stored.payload
    assert stored.metadata["recalled"] and stored.metadata["routing_choice"]["status"] == "dismissed"
    saved_quote = work.saved[reply.id].metadata["reply_to"]
    assert saved_quote["content"] == "" and saved_quote["recalled"]
    notice, = (event for event in work.saved.values() if event.type == "workspace.message.recalled")
    assert notice.payload["recalled_message_id"] == original.id
    assert notice.metadata["target_agents"] == ["__no_response__"]
    assert published == []
    work.run_effects()
    assert published == [notice]


@pytest.mark.parametrize(("viewer", "metadata", "work_started", "status", "detail"), [
    pytest.param(BEN, {}, False, 403, "Only the sender can recall this message", id="other-sender"),
    pytest.param(ANN, {"routing_choice": {"status": "assigned"}}, False, 409,
                 "Messages assigned to an agent cannot be recalled", id="assigned-original"),
    pytest.param(ANN, {"target_agents": ["agent-alpha"], "routing_assignment": {"agents": ["agent-alpha"]}}, False,
                 409, "Messages assigned to an agent cannot be recalled", id="assignment-copy"),
    pytest.param(ANN, {}, True, 409, "This message has already started agent work", id="approval-started"),
])
def test_recall_refusals_leave_the_message_intact(viewer, metadata, work_started, status, detail):
    original = original_message()
    original = replace(original, metadata={**original.metadata, **metadata})
    recall, work, published = operation(original, work_started=work_started)

    with pytest.raises(RecallRefused) as refused:
        recall.recall_message(viewer, original.id)

    assert (refused.value.status, str(refused.value)) == (status, detail)
    assert work.saved == {original.id: original}
    assert not work.committed_effects and not published
