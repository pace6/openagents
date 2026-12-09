"""A person's list of their direct chats, and their pin and star on each."""

import pytest

from app.business.direct_chats import (
    DirectChats, DmPreference, DmViewer, NotAParty, PairDetail, PairPreview, PairTotal,
    SignInRequired, session_key,
)

ADAM, MIA, VIC = "human:adam@acme.test", "human:mia@acme.test", "human:vic@acme.test"
AGENT = "openagents:agent-alpha"


class Work:
    def open(self):
        pass

    def write(self):
        pass

    def after_commit(self, effect):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass


class Memory:
    """Direct messages, stored read markers and preferences, as the adapters answer them."""

    def __init__(self, messages=(), stored=None, preferences=None):
        self.messages = list(messages)          # (source, target, timestamp)
        self.stored = stored or {}              # person -> {session key: read_at}
        self.saved = preferences or {}          # (person, session key) -> DmPreference

    @staticmethod
    def _pair(source, target):
        return (source, target) if source <= target else (target, source)

    # ConversationTotals
    def pairs(self):
        totals = {}
        for source, target, ts in self.messages:
            last, count = totals.get(self._pair(source, target), (0, 0))
            totals[self._pair(source, target)] = (max(last, ts), count + 1)
        return tuple(PairTotal(a, b, ts, n) for (a, b), (ts, n) in totals.items())

    def details(self, pairs, addresses, markers):
        out = {}
        for pair in pairs:
            key = session_key(pair.agent_a, pair.agent_b)
            rows = [m for m in self.messages if self._pair(m[0], m[1]) == (pair.agent_a, pair.agent_b)]
            source, _, ts = max(rows, key=lambda m: m[2])
            marker = markers.get(key)
            unread = 0 if marker is None else sum(
                1 for s, t, at in rows if at > marker and t in addresses and s not in addresses)
            out[key] = PairDetail(PairPreview("hello", source, ts), unread)
        return out

    # Messages
    def read_markers(self, person):
        return dict(self.stored.get(person, {}))

    # DirectPreferences
    def for_person(self, person):
        return {key: pref for (who, key), pref in self.saved.items() if who == person}

    def save(self, person, pair, change):
        stored = self.saved.get((person, pair), DmPreference(False, False))
        stored = DmPreference(stored.pinned if change.pinned is None else change.pinned,
                              stored.starred if change.starred is None else change.starred)
        self.saved[(person, pair)] = stored
        return stored


def chats(memory):
    return DirectChats(Work(), memory, memory, memory)


def listed(memory, viewer, markers=None):
    return chats(memory).list_conversations(viewer, markers or {}).conversations


def person(address):
    return DmViewer((address,), address.removeprefix("human:"))


# Rows 1, 21, 22, 23, 30 of the skipped cases.
PAIRS = {
    "adam-mine": (ADAM, "openagents:mine"),
    "mia-private-agent": (MIA, "openagents:private-agent"),
    "adam-mia": (ADAM, MIA),
    "mia-self": (MIA, MIA),
    "legacy": ("human:user", AGENT),
}


@pytest.mark.parametrize("viewer,expected", [
    (person(ADAM), {"adam-mine", "adam-mia", "legacy"}),
    (person(MIA), {"mia-private-agent", "adam-mia", "mia-self", "legacy"}),
    (person(VIC), {"legacy"}),
    (DmViewer((AGENT,), None), {"legacy"}),
    (DmViewer((AGENT, ADAM), None), {"adam-mine", "adam-mia", "legacy"}),
    (DmViewer(None, None), set(PAIRS)),
], ids=["person", "other-person", "third-person", "agent-without-owner", "agent-of-adam", "machine"])
def test_a_pair_is_shown_to_its_sides_and_pairs_without_a_person_to_everyone(viewer, expected):
    memory = Memory([(a, b, 100 + i) for i, (a, b) in enumerate(PAIRS.values())])
    shown = {tuple(row.agents) for row in listed(memory, viewer)}
    assert shown == {tuple(sorted(PAIRS[name])) for name in expected}


KEY = session_key(ADAM, AGENT)


@pytest.mark.parametrize("sent,stored,read_at,unread", [
    ({}, {}, None, None),
    ({KEY: 100_000}, {KEY: 200_000}, 200_000, 1),
    ({KEY: 300_000}, {}, 300_000, 0),
], ids=["no-marker", "stored-newer-wins", "sent-marker"])
def test_the_newer_read_marker_gives_read_at_and_unread(sent, stored, read_at, unread):
    # Rows 24 and 28.
    memory = Memory([(AGENT, ADAM, 200_000), (AGENT, ADAM, 300_000)], stored={"adam@acme.test": stored})
    [row] = listed(memory, person(ADAM), sent)
    assert (row.read_at, row.unread_count, row.message_count) == (read_at, unread, 2)


PAIR = session_key(MIA, VIC)


def test_pin_and_star_are_personal():
    # Row 29.
    memory = Memory([(MIA, VIC, 12345)])
    operation = chats(memory)
    assert operation.set_dm_preference(person(MIA), PAIR, True, True) == DmPreference(True, True)
    assert operation.set_dm_preference(person(VIC), PAIR, False, None) == DmPreference(False, False)
    assert operation.set_dm_preference(person(MIA), PAIR, False, None) == DmPreference(False, True)
    assert [(row.pinned, row.starred) for row in listed(memory, person(MIA))] == [(False, True)]
    assert [(row.pinned, row.starred) for row in listed(memory, person(VIC))] == [(False, False)]
    assert listed(memory, person(ADAM)) == ()


@pytest.mark.parametrize("viewer,refusal", [
    (person(ADAM), NotAParty),
    (DmViewer(None, None), SignInRequired),
], ids=["not-a-party", "token-only"])
def test_a_preference_is_refused_to_a_non_party_and_to_a_caller_without_a_person(viewer, refusal):
    # Row 29.
    memory = Memory([(MIA, VIC, 12345)])
    with pytest.raises(refusal):
        chats(memory).set_dm_preference(viewer, PAIR, True, None)
    assert memory.saved == {}
