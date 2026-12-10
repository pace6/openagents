"""A participant's room list: each room's newest message and their unread counts."""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from app.business.access import Principal
from app.business.conversations import ConversationMessages, Message, RoomUnread, merge_read_markers
from app.business.room_names import normalize_visibility
from app.business.shared_facts import Access, Agents

# Clients show "99+" above 99, so a room's unread count stops here.
UNREAD_CAP = 100
BUILTIN_ASSISTANT = "yumi"


def _person(viewer: Principal) -> str | None:
    return viewer.email if viewer.kind == "human" and viewer.email else None


@dataclass(frozen=True)
class RoomListing:
    """A room as the Workspace's room list shows it. `agents` are its stored agent members; `people` counts
    its people; `pinned` is whether the person the list was read for pinned it."""
    name: str
    title: str | None
    icon: str | None
    master_agent: str | None
    orchestration_mode: str | None
    response_mode: str | None
    orchestration_instruction: str | None
    workflow_id: str | None
    agents: tuple[str, ...]
    created_at: datetime | None
    last_event_at: int | None
    status: str | None
    starred: bool | None
    pinned: bool
    is_channel: bool | None
    visibility: str | None
    owner_email: str | None
    participants_can_invite: bool | None
    members_can_add_agents: bool | None
    director_email: str | None
    created_by: str | None
    forked_from: str | None
    personal: bool
    people: int


@dataclass(frozen=True)
class DiscoveredRoom:
    """A room the viewer may see, with its unread activity when the viewer sent or stored a marker for it."""
    room: RoomListing
    activity: RoomUnread | None


class RoomDirectory(Protocol):
    # [DRIVEN-PORT]: RoomDirectory.rooms(pinned_by)
    def rooms(self, pinned_by: str | None) -> list[RoomListing]:
        """Concept: the Workspace's rooms as its room list shows them.
        Contract: returns every room of the Workspace that is not deleted, with its stored agent members,
        its person count, whether it is a personal assistant room and whether the named person pinned it.
        It leaves out neither hidden rooms nor the built-in assistant. No lock.
        Not guaranteed: that a room stays visible to the reader.
        """


class RoomListPort(Protocol):
    # [DRIVING-PORT]: RoomListPort.read_room_previews(viewer, type_prefix, dm_addresses)
    def read_room_previews(self, viewer: Principal, type_prefix: str | None,
                           dm_addresses: tuple[str, ...] | None) -> Mapping[str, Message]:
        """Use case: R4.3.
        Concept: each room's newest message.
        Contract: returns the newest message of each room, of the type prefix when one is given. For a
        person it leaves out the rooms hidden from them and other people's direct messages in a room
        before the newest message is picked; any other caller gets every room's newest message. It opens no
        unit of work. Routers (app/routers/events.py) call it.
        """

    # [DRIVING-PORT]: RoomListPort.discover_rooms(viewer, sent_markers)
    def discover_rooms(self, viewer: Principal, sent_markers: Mapping[str, int]) -> list[DiscoveredRoom]:
        """Use case: R4.4.
        Concept: the rooms a participant can see, with their unread activity.
        Contract: returns the rooms not hidden from the viewer, in the directory's order, each with its
        unread activity where a stored or sent marker exists: counted from the newer of the two markers,
        over the last 30 days at most, stopping at 100. Outside a personal room the built-in assistant is
        neither an agent nor the master; a personal room is private, and another room's visibility
        defaults to public. It opens no unit of work. Routers (app/routers/network.py) call it.
        """


class RoomList:
    def __init__(self, access: Access, messages: ConversationMessages, unread_cutoff: Callable[[], int], *,
                 directory: RoomDirectory | None = None, agents: Agents | None = None):
        self.access = access
        self.messages = messages
        self.unread_cutoff = unread_cutoff
        self.directory = directory
        self.agents = agents

    def discover_rooms(self, viewer: Principal, sent_markers: Mapping[str, int]) -> list[DiscoveredRoom]:
        """The rooms the viewer may see, in the directory's order, with their activity.

        Outside a personal room the built-in assistant is neither a room's agent nor its master; a personal
        room is always private.
        """
        hidden = self.access.hidden_rooms(viewer)
        rooms = self.directory.rooms(_person(viewer))
        activity = self.read_room_activity(viewer, sent_markers, [room.name for room in rooms])
        builtin = self.agents.builtin_assistant()
        found = []
        for room in rooms:
            if room.name in hidden:
                continue
            drop = builtin and not room.personal
            found.append(DiscoveredRoom(replace(
                room,
                master_agent=None if drop and room.master_agent == BUILTIN_ASSISTANT else room.master_agent,
                agents=tuple(name for name in room.agents if not (drop and name == BUILTIN_ASSISTANT)),
                visibility="private" if room.personal else normalize_visibility(room.visibility, "public") or "public",
            ), activity.get(room.name)))
        return found

    def read_room_previews(self, viewer: Principal, type_prefix: str | None,
                           dm_addresses: tuple[str, ...] | None) -> Mapping[str, Message]:
        """A person's previews leave out their hidden rooms and other people's direct
        rows in a room, before the newest row is picked; every other caller is unfiltered."""
        if viewer.kind != "human":
            return self.messages.latest_per_room(type_prefix, None, None)
        return self.messages.latest_per_room(type_prefix, self.access.hidden_rooms(viewer), dm_addresses)

    def read_room_activity(self, viewer: Principal, sent_markers: Mapping[str, int],
                           rooms: Collection[str]) -> Mapping[str, RoomUnread]:
        """A room's marker is the newer of the stored and the sent one; only the markers
        of the rooms asked about that are not hidden are counted."""
        markers = dict(sent_markers)
        person = _person(viewer)
        if person:
            stored = {k: v for k, v in self.messages.read_markers(person).items() if not k.startswith("dm:")}
            markers = merge_read_markers(markers, stored)
        hidden = self.access.hidden_rooms(viewer)
        counted = {name: markers[name] for name in rooms if name in markers and name not in hidden}
        return self.messages.room_activity(counted, (viewer.email or "").lower(), self.unread_cutoff(), UNREAD_CAP)
