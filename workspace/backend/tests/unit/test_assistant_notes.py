"""Assistant-note rules with memory port implementations."""

import asyncio

import pytest

from app.business.access import Principal
from app.business.assistant_notes import ASSISTANTS, AssistantNote, AssistantNoteOperations, AssistantNoteRefused
from app.business.conversations import Message
from tests.unit.shared_facts import MemoryAccess, MemoryAgents, MemoryMessages, agent_value, room_value
from tests.unit.test_direct_messages import MemoryWork
from tests.unit.test_room_lifecycle import MemoryRoomWrites


OWNER = Principal("human", email="owner@demo.test", role="member")
ANCHOR = "anchor"
ROOM = "pace6-room"
AGENTS = ("connector", "golf", "grok", "pixa")


class MemoryAssistantNotes:
    def __init__(self, work, reachable):
        self.work = work
        self.reachable_agents = set(reachable)
        self.live_notes = {}

    def reachable(self, agent_names):
        return self.reachable_agents.intersection(agent_names)

    def live(self, source_id, agent):
        return self.live_notes.get((source_id, agent))

    def save(self, draft):
        key = (draft.source.id, draft.agent.agent_name)
        if key in self.live_notes:
            return None
        source = draft.source
        note = AssistantNote("new-note", "private-attempt", ROOM, source.id, draft.owner,
                             draft.agent.agent_name, 100, 1000)
        self.live_notes[key] = note
        self.work.writes[source.id] = draft.marked_source(note)
        self.work.writes[note.id] = draft.message(note)
        return note


class MemoryDelivery:
    def __init__(self):
        self.items = []

    async def deliver(self, item):
        self.items.append(item)


def operation(chip=None, *, agent="connector", live=False):
    work = MemoryWork()
    metadata = {} if chip is None else {ASSISTANTS: {agent: chip}}
    anchor = Message(ANCHOR, "ws", "workspace.message.posted", "human:other@demo.test",
                     f"channel/{ROOM}", 1, {"content": "Context"}, metadata, "channel")
    work.saved[anchor.id] = anchor
    messages = MemoryMessages()
    messages.messages = work.saved
    agents = MemoryAgents([agent_value(name, owner_email=OWNER.email) for name in AGENTS])
    rooms = MemoryRoomWrites(work, agents)
    rooms.rooms[ROOM] = room_value(ROOM)
    rooms.agents[ROOM] = list(AGENTS)
    access = MemoryAccess()
    access.viewable_rooms.add((OWNER, ROOM))
    notes = MemoryAssistantNotes(work, AGENTS)
    if live:
        notes.live_notes[ANCHOR, agent] = AssistantNote(
            "old-note", "old-attempt", ROOM, ANCHOR, OWNER.email, agent, 1, 1000,
        )
    delivery = MemoryDelivery()
    return AssistantNoteOperations(work, notes, messages, rooms, agents, access, delivery), work, delivery


def test_hand_to_assistant_only_saves_the_note_and_delivers_after_commit():
    notes, work, delivery = operation()

    notes.hand_to_assistant(OWNER, ANCHOR, "golf", "@other@demo.test https://example.test/")

    assert work.commits == 1
    saved, = [message for id_, message in work.saved.items() if id_ != ANCHOR]
    assert saved.metadata["target_agents"] == ["golf"]
    assert delivery.items == []
    effect, = work.committed_effects
    asyncio.run(effect.run())
    assert delivery.items == [saved]


@pytest.mark.parametrize(("previous_agent", "chip", "live", "selected", "refused"), [
    pytest.param("connector", {"delivered": False}, True, "connector", True, id="live"),
    pytest.param("connector", {"delivered": False}, False, "connector", False, id="expired-unread"),
    pytest.param("connector", {"delivered": True}, False, "connector", True, id="expired-read"),
    pytest.param("connector", {"delivered": True}, False, "grok", False, id="another-agent"),
    pytest.param("pixa", {"delivered": False, "missed": True}, False, "pixa", False, id="missed"),
])
def test_hand_to_assistant_keeps_retry_rules_after_a_previous_attempt(previous_agent, chip, live, selected, refused):
    notes, work, _ = operation(chip, agent=previous_agent, live=live)

    if refused:
        with pytest.raises(AssistantNoteRefused, match="This message was already sent to that bot") as error:
            notes.hand_to_assistant(OWNER, ANCHOR, selected, "Edited note")
        assert error.value.status == 409
        assert work.commits == 0
    else:
        source = notes.hand_to_assistant(OWNER, ANCHOR, selected, "Edited note")
        assert source.metadata[ASSISTANTS][selected]["delivered"] is False
        assert work.commits == 1


def test_assistant_candidates_leaves_out_the_agent_with_a_live_note():
    notes, _, _ = operation({"delivered": False}, live=True)

    candidates = notes.assistant_candidates(OWNER, ANCHOR)

    assert [agent.agent_name for agent in candidates] == ["golf", "grok", "pixa"]
