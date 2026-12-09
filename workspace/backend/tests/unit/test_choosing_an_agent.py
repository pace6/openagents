"""Choosing an agent for a message whose sender was asked which agent should answer."""

import asyncio
from dataclasses import dataclass, replace

import pytest

from app.business.conversations import AppendedMessage, Message
from app.business.room_messages import RoomAddress, RoomPostMessage, RoutingAssignment
from app.business.routing_choice import (
    ChoiceRequest, RefusalKind, RoutingChoice, RoutingChoiceRefused, SENDER_ONLY, UNAVAILABLE,
)

SENDER, OTHER = "agent-owner@issue.test", "requester@issue.test"
ROOM = "choice-authority"
PENDING = {"status": "pending", "requester_email": SENDER, "candidates": ["agent-alpha", "agent-beta"]}


@dataclass(frozen=True)
class Room:
    id: str
    name: str
    status: str = "active"
    owner_email: str | None = SENDER
    service_id: str | None = None


@dataclass(frozen=True)
class Agent:
    agent_name: str
    status: str = "online"
    owner_email: str | None = SENDER


class Memory:
    """The workspace as the operation's ports see it; writes land only on commit."""

    def __init__(self, metadata=None):
        self.messages = {"post": Message(
            "post", "ws", "workspace.message.posted", f"human:{SENDER}", f"channel/{ROOM}", 1,
            {"content": "Review the report", "message_type": "chat"},
            {"routing_choice": dict(PENDING)} if metadata is None else metadata, "channel")}
        self.rooms = {ROOM: Room("room-1", ROOM)}
        self.agents = {"agent-alpha": Agent("agent-alpha"), "agent-beta": Agent("agent-beta")}
        self.members = {("room-1", "agent-alpha"), ("room-1", "agent-beta")}
        self.access = {}
        self.posts, self.delivered, self.pending = [], [], []

    # UnitOfWork
    def open(self):
        self.pending = []

    def write(self):
        pass

    def commit(self):
        for apply in self.pending:
            apply()
        self.pending = []

    def rollback(self):
        self.pending = []

    def after_commit(self, effect):
        self.pending.append(effect)

    # RoutingChoiceFacts
    def original(self, message_id):
        return self.messages.get(message_id)

    def room(self, name):
        room = self.rooms.get(name)
        return room if room and room.status == "active" else None

    def can_view(self, room):
        return True

    def agent(self, name):
        return self.agents.get(name)

    def in_room(self, room, agent):
        return (room.id, agent) in self.members

    def room_request_access(self, workspace, room, agent, email):
        return self.access.get(agent.agent_name, "yes")

    def latest_human_message(self, target):
        return None

    def may_post(self):
        return True

    def save_choice(self, original, choice):
        saved = replace(original, metadata={**(original.metadata or {}), "routing_choice": choice})
        self.pending.append(lambda: self.messages.__setitem__(original.id, saved))

    def draft(self, source, target, visibility, payload, metadata):
        return RoomPostMessage(f"copy-{len(self.posts) + 1}", "ws", "workspace.message.posted", source,
                               RoomAddress(target), 2, payload, metadata, visibility)

    # RoomActivity
    def workflow(self, room):
        return None

    def stopped(self, room):
        return False

    # RoomMessageStaging: an assigned copy is addressed only to the chosen agents.
    async def stage_message(self, message, prepared=None, **_):
        assert isinstance(prepared, RoutingAssignment)
        saved = replace(message, metadata={**message.metadata, "target_agents": list(prepared.agents)})
        self.pending.append(lambda: self.posts.append(saved))
        return AppendedMessage(saved, ())

    # RoutingChoiceDelivery
    def dismissed(self, original):
        self.delivered.append(("dismissed", original.id))

    def assigned(self, posted):
        self.delivered.append(("assigned", posted.message.id))


def choose(memory, agent, *, person=SENDER, reclassify=False):
    operation = RoutingChoice(memory, memory, memory, memory, memory, memory)
    return asyncio.run(operation.resolve(ChoiceRequest("ws", person, "post", agent, reclassify)))


def refused(memory, agent, **kwargs):
    with pytest.raises(RoutingChoiceRefused) as refusal:
        choose(memory, agent, **kwargs)
    return refusal.value.kind, refusal.value.reason


@pytest.mark.parametrize(("person", "metadata", "reclassify"), [
    pytest.param(OTHER, None, False, id="another-person"),
    pytest.param(OTHER, {"target_agents": ["__no_response__"]}, True, id="another-person-reclassifies"),
])
def test_only_the_sender_chooses_and_a_reclassify_asks_for_the_signed_in_sender(person, metadata, reclassify):
    memory = Memory(metadata)

    assert refused(memory, "agent-beta", person=person, reclassify=reclassify) == (RefusalKind.FORBIDDEN, SENDER_ONLY)
    assert memory.posts == [] and memory.delivered == []

    # The sender's own reclassify names the sender as requester, whatever the message carried.
    spoofed = Memory({"target_agents": ["__no_response__"],
                      "routing_choice": {"status": "pending", "requester_email": OTHER, "candidates": ["spoof"]}})
    assigned = choose(spoofed, "agent-alpha", reclassify=True)
    assert (assigned["requester_email"], assigned["candidates"]) == (SENDER, ["agent-alpha"])


@pytest.mark.parametrize("agent", ["agent-alpha", None], ids=["assign", "dismiss"])
def test_a_choice_is_made_once(agent):
    memory = Memory()

    first = choose(memory, agent)
    again = choose(memory, agent)

    assert again == first == memory.messages["post"].metadata["routing_choice"]
    if agent is None:
        assert first["status"] == "dismissed"
        assert memory.posts == [] and memory.delivered == [("dismissed", "post")]
        return
    copy, = memory.posts
    assert first == {**PENDING, "status": "assigned", "agent": "agent-alpha", "assignment_event_id": copy.id}
    assert copy.metadata["target_agents"] == ["agent-alpha"]
    assert copy.metadata["routing_assignment"] == {"message_id": "post", "agent": "agent-alpha", "thread_id": "room-1"}
    assert copy.source == f"human:{SENDER}" and copy.payload["content"] == "Review the report"
    assert memory.delivered == [("assigned", copy.id)]


@pytest.mark.parametrize(("change", "reclassify"), [
    pytest.param(lambda m: m.access.update({"agent-beta": "no"}), False, id="no-request-access"),
    pytest.param(lambda m: m.messages.update(post=replace(m.messages["post"], metadata={
        "routing_choice": {**PENDING, "candidates": ["agent-alpha"]}})), False, id="not-a-candidate"),
    pytest.param(lambda m: m.agents.pop("agent-beta"), False, id="no-such-agent"),
    pytest.param(lambda m: m.agents.update({"agent-beta": Agent("agent-beta", "removed")}), False, id="removed"),
    pytest.param(lambda m: m.members.discard(("room-1", "agent-beta")), False, id="not-in-the-room"),
    pytest.param(lambda m: m.agents.update({"agent-beta": Agent("agent-beta", "offline")}), True,
                 id="offline-on-reclassify"),
])
def test_an_agent_no_longer_available_to_the_sender_is_refused(change, reclassify):
    memory = Memory({"target_agents": ["__no_response__"]} if reclassify else None)
    change(memory)
    before = memory.messages["post"]

    assert refused(memory, "agent-beta", reclassify=reclassify) == (RefusalKind.FORBIDDEN, UNAVAILABLE)
    assert memory.messages["post"] == before
    assert memory.posts == [] and memory.delivered == []
