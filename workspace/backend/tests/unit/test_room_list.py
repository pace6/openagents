"""A participant's room list: each room's newest message and their unread counts."""

import pytest

from app.business.access import Principal
from app.business.conversations import Message, RoomUnread
from app.business.direct_chats import dm_pair_visible
from app.business.room_list import RoomList, RoomListing
from tests.unit.shared_facts import MemoryAccess, MemoryAgents

WID = "11111111-1111-4111-8111-111111111111"
ADAM, MIA, VIC = "adam@acme.test", "mia@acme.test", "vic@acme.test"


def message(id, room, source, timestamp, *, visibility="channel", metadata=None):
    return Message(id, WID, "workspace.message.posted", source, f"channel/{room}", timestamp,
                   {"content": id}, metadata or {}, visibility)


class MemoryMessages:
    """Room messages and stored read markers, as the PostgreSQL adapter answers them."""

    def __init__(self, messages=(), stored=None):
        self.messages = list(messages)
        self.stored = stored or {}              # person -> {session id: read_at}

    def read_markers(self, person):
        return dict(self.stored.get(person, {}))

    def latest_per_room(self, type_prefix, hidden_rooms, dm_addresses):
        latest = {}
        for row in self.messages:
            room = row.target.removeprefix("channel/")
            if type_prefix and not row.type.startswith(type_prefix):
                continue
            if hidden_rooms and room in hidden_rooms:
                continue
            if (dm_addresses is not None and row.visibility == "direct"
                    and not dm_pair_visible(row.source, row.target, dm_addresses)):
                continue
            if room not in latest or (row.timestamp, row.id) > (latest[room].timestamp, latest[room].id):
                latest[room] = row
        return latest

    def room_activity(self, markers, viewer_email, cutoff, cap):
        out = {}
        for room, read_at in markers.items():
            rows = sorted((m for m in self.messages if m.target == f"channel/{room}" and m.timestamp > read_at
                           and m.timestamp >= cutoff and m.source != f"human:{viewer_email}"),
                          key=lambda m: m.timestamp, reverse=True)[:cap]
            done = [m.timestamp for m in rows if viewer_email and m.source.startswith("openagents:")
                    and (m.metadata or {}).get("requester_email") == viewer_email]
            out[room] = RoomUnread(read_at, len(rows), max(done) if done else None)
        return out


PEOPLE = {email: Principal("human", email=email) for email in (ADAM, MIA, VIC)}
MACHINE = Principal("machine")
AGENT = Principal("agent", agent_name="agent-alpha", owner_email=VIC)


def person(email):
    return PEOPLE[email]


@pytest.mark.parametrize("viewer,expected", [
    (PEOPLE[VIC], {"open": "older"}),
    (PEOPLE[MIA], {"open": "mia-direct", "secret": "private"}),
    (MACHINE, {"open": "adam-direct", "secret": "private"}),
    (AGENT, {"open": "adam-direct", "secret": "private"}),
], ids=["third-member", "member", "token-only", "identified-agent"])
def test_previews_leave_out_a_persons_hidden_rooms_and_other_peoples_direct_rows(viewer, expected):
    messages = MemoryMessages([
        message("private", "secret", f"human:{MIA}", 1),
        message("older", "open", f"human:{MIA}", 1),
        message("mia-direct", "open", f"human:{MIA}", 2, visibility="direct"),
        message("adam-direct", "open", f"human:{ADAM}", 3, visibility="direct"),
    ])
    access = MemoryAccess()
    access.hidden[person(VIC)] = frozenset({"secret"})
    access.hidden[AGENT] = frozenset({"secret"})
    rooms = RoomList(access, messages, lambda: 0)
    addresses = (f"human:{viewer.email}",) if viewer.kind == "human" else None
    got = rooms.read_room_previews(viewer, "workspace.message", addresses)
    assert {room: row.id for room, row in got.items()} == expected


@pytest.mark.parametrize("who,stored,sent,expected", [
    (ADAM, None, {"general": 150_000}, (150_000, 3)),
    (ADAM, 300_000, {"general": 150_000}, (300_000, 1)),
    (ADAM, 300_000, {}, (300_000, 1)),
    (ADAM, 300_000, {"general": 400_000}, (400_000, 0)),
    (MIA, 300_000, {}, None),
], ids=["sent-only", "stored-newer-wins", "stored-alone", "sent-newer-wins", "markers-are-per-person"])
def test_a_rooms_marker_is_the_newer_of_the_stored_and_the_sent(who, stored, sent, expected):
    messages = MemoryMessages([message(f"m{ts}", "general", "openagents:agent-alpha", ts)
                               for ts in (200_000, 300_000, 400_000)],
                              {ADAM: {"general": stored}} if stored else {})
    activity = RoomList(MemoryAccess(), messages, lambda: 0).read_room_activity(person(who), sent, ["general"])
    got = activity.get("general")
    assert (got and (got.read_at, got.unread_count)) == expected


@pytest.mark.parametrize("who,expected", [
    (ADAM, RoomUnread(100, 1, 150)),
    (MIA, RoomUnread(100, 2, None)),
], ids=["adam", "mia"])
def test_only_markers_of_rooms_asked_about_and_not_hidden_count_and_activity_is_per_viewer(who, expected):
    messages = MemoryMessages([
        message("answer", "general", "openagents:agent-alpha", 150, metadata={"requester_email": ADAM}),
        message("mine", "general", f"human:{ADAM}", 160),
        message("hidden", "hidden", "openagents:agent-alpha", 170),
    ])
    access = MemoryAccess()
    access.hidden[person(who)] = frozenset({"hidden"})
    sent = {"general": 100, "not-visible": 0, "hidden": 0}
    activity = RoomList(access, messages, lambda: 0).read_room_activity(person(who), sent, ["general", "hidden"])
    assert activity == {"general": expected}


class MemoryRoomDirectory:
    """The Workspace's rooms with the agents stored in each, as the PostgreSQL adapter reads them."""

    def __init__(self):
        self.agents = {"general": ["agent-alpha"], "secret-2": []}
        self.private = {"secret-2": MIA}

    def rooms(self, pinned_by):
        return [RoomListing(
            name=name, title=None, icon=None, master_agent=None, orchestration_mode=None, response_mode=None,
            orchestration_instruction=None, workflow_id=None, agents=tuple(agents), created_at=None,
            last_event_at=None, status="active", starred=None, pinned=False, is_channel=None,
            visibility="private" if name in self.private else "public", owner_email=self.private.get(name),
            participants_can_invite=None, members_can_add_agents=None, director_email=None,
            created_by=None, forked_from=None, personal=False, people=0,
        ) for name, agents in self.agents.items()]


@pytest.mark.parametrize("hidden,expected", [
    ((), [("general", ("agent-alpha", "agent-beta")), ("secret-2", ())]),
    (("secret-2",), [("general", ("agent-alpha", "agent-beta"))]),
], ids=["visible", "hidden"])
def test_discover_lists_the_rooms_access_shows_with_an_added_agent_among_its_participants(hidden, expected):
    directory = MemoryRoomDirectory()
    access = MemoryAccess()
    access.hidden[person(ADAM)] = frozenset(hidden)
    rooms = RoomList(access, MemoryMessages(), lambda: 0, directory=directory, agents=MemoryAgents())
    directory.agents["general"].append("agent-beta")
    found = rooms.discover_rooms(person(ADAM), {})
    assert [(room.room.name, room.room.agents) for room in found] == expected
