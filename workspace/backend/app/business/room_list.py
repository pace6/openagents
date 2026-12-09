"""A participant's room list: each room's newest message and their unread counts."""

from collections.abc import Callable, Collection, Mapping
from typing import Protocol

from app.business.access import Principal
from app.business.conversations import Message, Messages, RoomActivity, merge_read_markers
from app.business.shared_facts import Access

# Clients show "99+" above 99, so a room's unread count stops here.
UNREAD_CAP = 100


def _person(viewer: Principal) -> str | None:
    return viewer.email if viewer.kind == "human" and viewer.email else None


class RoomListPort(Protocol):
    def read_room_previews(self, viewer: Principal, type_prefix: str | None,
                           dm_addresses: tuple[str, ...] | None) -> Mapping[str, Message]: ...

    def read_room_activity(self, viewer: Principal, sent_markers: Mapping[str, int],
                           rooms: Collection[str]) -> Mapping[str, RoomActivity]: ...


class RoomList:
    def __init__(self, access: Access, messages: Messages, unread_cutoff: Callable[[], int]):
        self.access = access
        self.messages = messages
        self.unread_cutoff = unread_cutoff

    def read_room_previews(self, viewer: Principal, type_prefix: str | None,
                           dm_addresses: tuple[str, ...] | None) -> Mapping[str, Message]:
        """A person's previews leave out their hidden rooms and other people's direct
        rows in a room, before the newest row is picked; every other caller is unfiltered."""
        if viewer.kind != "human":
            return self.messages.latest_per_room(type_prefix, None, None)
        return self.messages.latest_per_room(type_prefix, self.access.hidden_rooms(viewer), dm_addresses)

    def read_room_activity(self, viewer: Principal, sent_markers: Mapping[str, int],
                           rooms: Collection[str]) -> Mapping[str, RoomActivity]:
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
