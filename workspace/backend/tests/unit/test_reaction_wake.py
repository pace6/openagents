"""Exercise reaction writes and feedback wakes through in-memory ports."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.business.access import Principal
from app.business.conversations import Message
from app.business.reactions import ReactedBy, ReactionKey, Reactions, ReactionWake
from tests.unit.shared_facts import MemoryAccess, MemoryAgents, MemoryMessages, MemoryRooms, agent_value, room_value


WORKSPACE = "workspace"
PERSON = "mia@acme.test"
EMOJI = "\U0001f440"
KEY = ReactionKey("bot-msg", PERSON, EMOJI)
BOT_TEXT = "\u0e22\u0e2d\u0e14\u0e02\u0e32\u0e22\u0e40\u0e14\u0e37\u0e2d\u0e19\u0e19\u0e35\u0e49 1.2 \u0e25\u0e49\u0e32\u0e19"


class MemoryReactions(MemoryMessages):
    def __init__(self, message):
        super().__init__((message,))
        self.rows = set()
        self.pending = None
        self.written = False
        self.jobs = []

    def open(self):
        self.pending = self.rows.copy()
        self.written = False

    def write(self):
        self.written = True

    def commit(self):
        assert self.written
        self.rows = self.pending
        self.pending = None

    def rollback(self):
        self.pending = None

    def get(self, message_id, *, lock=False):
        assert (self.pending is not None) == lock
        return super().get(message_id, lock=lock)

    def existing(self, key):
        if key in self.pending:
            return SimpleNamespace(remove=lambda: self.pending.remove(key))
        return None

    def add(self, key):
        self.pending.add(key)

    def people(self, message_ids):
        return tuple(ReactedBy(key.message_id, key.emoji, key.email)
                     for key in self.rows if key.message_id in message_ids)

    def schedule(self, workspace_id, key):
        assert self.pending is None and key in self.rows
        self.jobs.append((workspace_id, key))


class MemoryReactionWake:
    def __init__(self, message, *, active=True, allowed=True):
        self.messages = MemoryMessages((message,))
        self.agents = MemoryAgents((agent_value("nok"),))
        self.access = MemoryAccess()
        self.person = Principal("human", email=PERSON)
        if allowed:
            self.access.usable_agents.add((self.person, "nok"))
        self.active = active
        self.claimed = set()
        self.invoked = []

    def availability(self, workspace_id, agent):
        return self.active and (workspace_id, agent) == (WORKSPACE, "nok")

    def sender(self, workspace_id, source):
        return self.person if (workspace_id, source) == (WORKSPACE, f"human:{PERSON}") else None

    def claim(self, key):
        fresh = key not in self.claimed
        self.claimed.add(key)
        return fresh

    def invoke(self, workspace_id, agent, key, trigger):
        self.invoked.append((workspace_id, agent, trigger))


def bot_answer(content):
    return Message(KEY.message_id, WORKSPACE, "workspace.message.posted", "openagents:nok", "channel/react", 1,
                   {"content": content, "message_type": "chat"}, {}, "channel")


def wake_operation(memory):
    return ReactionWake(memory, memory, lambda _: "user", lambda: "reaction-id", lambda: 2,
                        memory.messages, memory.agents, memory.access)


def test_adding_a_reaction_wakes_its_author_once_in_the_claim_window():
    text = BOT_TEXT + " " + "x" * 310
    answer = bot_answer(text)
    storage = MemoryReactions(answer)
    actor = Principal("human", email=PERSON)
    rooms = MemoryRooms((room_value("react"),))
    access = MemoryAccess()
    access.viewable_rooms.add((actor, "react"))
    reactions = Reactions(storage, storage, storage, rooms, access, storage)
    feedback = MemoryReactionWake(answer)
    wake = wake_operation(feedback)

    def toggle(active):
        reactions.set_reaction(WORKSPACE, actor, "member", KEY.message_id, KEY.emoji, active)

    toggle(True)
    [job] = storage.jobs
    wake.wake(*job)

    [(workspace_id, agent, trigger)] = feedback.invoked
    assert (workspace_id, agent, trigger.source, trigger.target) == (WORKSPACE, "nok", f"human:{PERSON}", "channel/react")
    assert trigger.metadata["target_agents"] == ["nok"]
    content = trigger.payload["content"]
    assert trigger.metadata["reaction"] == {"message_id": KEY.message_id, "emoji": EMOJI, "by": PERSON, "text": content}
    assert content.startswith(f'user reacted {EMOJI} to your message in this thread: "{text[:300]}\u2026"\n')
    assert "NO_REPLY" in content

    toggle(True)
    toggle(False)
    assert storage.jobs == [job]
    assert storage.rows == set()
    toggle(True)
    assert storage.jobs == [job, job]
    wake.wake(*storage.jobs[-1])
    assert len(feedback.invoked) == 1


@pytest.mark.parametrize(("source", "active", "allowed"), [
    pytest.param("human:adam@acme.test", True, True, id="non-bot"),
    pytest.param("openagents:nok", False, True, id="inactive-bot"),
    pytest.param("openagents:nok", True, False, id="person-cannot-use-bot"),
])
def test_ineligible_reactions_do_not_claim_or_wake(source, active, allowed):
    answer = replace(bot_answer(BOT_TEXT), source=source)
    feedback = MemoryReactionWake(answer, active=active, allowed=allowed)

    wake_operation(feedback).wake(WORKSPACE, KEY)

    assert feedback.claimed == set()
    assert feedback.invoked == []
