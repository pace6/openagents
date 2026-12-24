"""Deleting a bot's message through its driving operation and memory ports."""

import json
from dataclasses import replace

import pytest

from app.business.access import Principal
from app.business.conversations import Message
from app.business.message_withdrawal import MessageWithdrawals
from app.business.use_cases.delete_bot_message import DeleteBotMessage, DeleteRefused
from tests.unit.shared_facts import MemoryAccess, MemoryAgents, MemoryRooms, agent_value, room_value
from tests.unit.test_direct_messages import MemoryWork
from tests.unit.test_message_recall import MemoryRecallMessages


ANN = Principal("human", email="ann@acme.test")
BEN = Principal("human", email="ben@acme.test")


class MemoryApprovalWithdrawals:
    def __init__(self):
        self.ended, self.held = [], ()

    def find_held_cards(self, workspace, room, message_id):
        return self.held if (workspace, room, message_id) == ("workspace", "room", "said") else ()

    def end_request(self, workspace, approval_id, card_id):
        self.ended.append((workspace, approval_id, card_id))


def bot_message(kind="chat", **changes):
    return replace(Message(
        "said", "workspace", "workspace.message.posted", "openagents:helper", "channel/room", 1,
        {"content": "secret words", "message_type": kind, "sender_name": "helper",
         "attachments": [{"filename": "secret.txt"}], "unknown": "secret"},
        {"target_agents": ["other"], "in_reply_to": "question", "todos": [{"content": "secret"}], "unknown": "secret",
         "orchestration": {"root_id": "question", "step": 1, "action": "next", "task": "secret", "reason": "secret"}},
        "channel"), **changes)


def operation(message, *replies, sees_room=True):
    work, access = MemoryWork(), MemoryAccess()
    if sees_room:
        access.viewable_rooms.update((viewer, "room") for viewer in (ANN, BEN))
    messages = MemoryRecallMessages(work, (message, *replies))
    agents = MemoryAgents((agent_value("helper", owner_email="Ann@Acme.test"), agent_value("ownerless")))
    published, approvals = [], MemoryApprovalWithdrawals()
    delete = DeleteBotMessage(work, messages, MemoryRooms((room_value("room"),)), agents, access,
                              MessageWithdrawals(work, messages, published.append), approvals, lambda: 10)
    return delete, work, published, approvals


@pytest.mark.parametrize("kind", ["chat", "approval", "thinking", "status", "todos"])
def test_the_owner_empties_any_kind_of_message_and_its_quotes(kind):
    message = bot_message(kind)
    reply = replace(message, id="reply", source="human:ben@acme.test", payload={"content": "reply"},
                    metadata={"reply_to": {"message_id": "said", "content": "secret words"}})
    delete, work, published, _ = operation(message, reply)

    result = delete.delete_bot_message(ANN, "said")

    assert result.message_id == "said" and delete.delete_bot_message(ANN, "said") == result
    stored = work.saved["said"]
    assert "secret" not in json.dumps([stored.payload, stored.metadata])
    assert stored.payload == {"content": "", "message_type": kind, "sender_name": "helper"}
    assert stored.metadata == {
        "target_agents": ["other"], "in_reply_to": "question",
        "orchestration": {"root_id": "question", "step": 1, "action": "next"},
        "recalled": True, "recalled_at": 10, "recalled_by": "human:ann@acme.test",
    }
    assert work.saved["reply"].metadata["reply_to"] == {"message_id": "said", "content": "", "recalled": True}
    notice, = (event for event in work.saved.values() if event.type == "workspace.message.recalled")
    assert (notice.source, notice.payload["recalled_message_id"]) == ("human:ann@acme.test", "said")
    assert work.commits == 1 and published == []
    work.run_effects()
    assert published == [notice]


@pytest.mark.parametrize(("viewer", "changes", "sees_room", "status"), [
    pytest.param(BEN, {}, True, 403, id="not-the-owner"),
    pytest.param(Principal("machine"), {}, True, 403, id="not-a-person"),
    pytest.param(ANN, {"source": "openagents:ownerless"}, True, 403, id="bot-without-owner"),
    pytest.param(ANN, {"source": "openagents:gone"}, True, 403, id="unknown-bot"),
    pytest.param(ANN, {"source": "human:ann@acme.test"}, True, 403, id="a-persons-message"),
    pytest.param(ANN, {"type": "workspace.message.recalled"}, True, 403, id="not-a-message"),
    pytest.param(ANN, {"target": "human:ann@acme.test"}, True, 409, id="direct-chat"),
    pytest.param(ANN, {}, False, 403, id="hidden-room"),
    pytest.param(ANN, {"metadata": {"routing_assignment": {"message_id": "x"}}}, True, 409, id="hand-off-copy"),
])
def test_refusals_leave_the_message_intact(viewer, changes, sees_room, status):
    message = bot_message(**changes)
    delete, work, published, approvals = operation(message, sees_room=sees_room)

    with pytest.raises(DeleteRefused) as refused:
        delete.delete_bot_message(viewer, "said")

    assert refused.value.status == status
    assert work.saved == {"said": message} and not published and not approvals.ended


def test_an_unknown_message_is_refused_as_one_of_another_owner():
    delete, *_ = operation(bot_message())
    with pytest.raises(DeleteRefused, match="Only the bot's owner"):
        delete.delete_bot_message(ANN, "missing")


@pytest.mark.parametrize(("kind", "ended"), [
    ("approval", [("workspace", "request", "said")]), ("chat", []),
])
def test_only_an_approval_card_ends_its_request(kind, ended):
    delete, _, _, approvals = operation(bot_message(kind, metadata={"approval_id": "request"}))
    delete.delete_bot_message(ANN, "said")
    assert approvals.ended == ended


def test_a_held_message_takes_its_waiting_cards_and_requests_with_it():
    message = bot_message()
    card = replace(bot_message("approval", metadata={"approval_id": "request"}), id="card")
    delete, work, published, approvals = operation(message, card)
    approvals.held = (("request", "card"),)

    assert delete.delete_bot_message(ANN, "said").message_id == "said"

    assert "secret" not in json.dumps([work.saved["card"].payload, work.saved["card"].metadata])
    assert work.saved["card"].metadata["recalled"] is True
    assert approvals.ended == [("workspace", "request", "card")] and work.commits == 1
    work.run_effects()
    assert [notice.payload["recalled_message_id"] for notice in published] == ["said", "card"]
