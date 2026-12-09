"""Room inventory, activity and search for bot tools."""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Protocol, TypeVar

from app.business.bot_tools import BotRoomName, BotToolActor
from app.business.conversations import ConversationReadPort, LatestHistory, Message, RoomHistory, UnitOfWork


T = TypeVar("T")
RoomMessages = Callable[[int, int], Iterable[Message]]


@dataclass(frozen=True)
class ActivityItem:
    room: BotRoomName
    count: int
    recent: tuple[Message, ...]


class BotRoomReadFacts(Protocol):
    def rooms(self, bot: BotToolActor, requester: str, *, bot_self: bool) -> tuple[BotRoomName, ...]:
        """Active non-DM memberships. When another person or bot asks, use their current Access rights."""
        ...

    def activity(self, rooms: tuple[str, ...], since: int) -> Iterable[tuple[str, int]]: ...

    def recent(self, room: str, since: int, limit: int) -> Iterable[Message]: ...

    def matches(self, rooms: tuple[str, ...], words: tuple[str, ...], offset: int, limit: int) -> Iterable[Message]: ...


class BotRoomReadPort(Protocol):
    def read(self, bot: BotToolActor, asker: str, name: str,
             present: Callable[[BotRoomName, RoomMessages], T]) -> T | tuple[BotRoomName, ...]: ...

    def activity(self, bot: BotToolActor, asker: str, hours: int,
                 present: Callable[[Callable[[int, int], Iterator[ActivityItem]]], T]) -> T | None: ...

    def search(self, bot: BotToolActor, asker: str, words: tuple[str, ...],
               present: Callable[[dict[str, BotRoomName], RoomMessages], T]) -> T: ...


class BotRoomReads:
    def __init__(self, work: UnitOfWork, facts: BotRoomReadFacts, conversations: ConversationReadPort):
        self.work = work
        self.facts = facts
        self.conversations = conversations

    def _rooms(self, bot: BotToolActor, asker: str) -> tuple[BotRoomName, ...]:
        return self.facts.rooms(bot, asker, bot_self=asker == f"openagents:{bot.agent_name}")

    def read(self, bot: BotToolActor, asker: str, name: str,
             present: Callable[[BotRoomName, RoomMessages], T]) -> T | tuple[BotRoomName, ...]:
        def read():
            rooms = self._rooms(bot, asker)
            target = next((room for room in rooms if name in (room.name.casefold(),
                                                              (room.title or room.name).casefold())), None)
            if target is None:
                return rooms
            return present(target, lambda offset, limit: self.conversations.read_room(
                RoomHistory(target.name, LatestHistory(limit, offset))).rows)

        return self._read(read)

    def activity(self, bot: BotToolActor, asker: str, hours: int,
                 present: Callable[[Callable[[int, int], Iterator[ActivityItem]]], T]) -> T | None:
        def read():
            rooms = {room.name: room for room in self._rooms(bot, asker)}
            if not rooms:
                return None

            def items(snapshot: int, offset: int) -> Iterator[ActivityItem]:
                since = snapshot - hours * 3600 * 1000
                active = list(self.facts.activity(tuple(rooms), since))
                quiet = [(name, 0) for name in sorted(set(rooms) - {name for name, _ in active})]
                for name, count in (active + quiet)[offset:]:
                    recent = tuple(self.facts.recent(name, since, 4)) if count else ()
                    yield ActivityItem(rooms[name], count, recent[::-1])

            return present(items)

        return self._read(read)

    def search(self, bot: BotToolActor, asker: str, words: tuple[str, ...],
               present: Callable[[dict[str, BotRoomName], RoomMessages], T]) -> T:
        def read():
            rooms = {room.name: room for room in self._rooms(bot, asker)}
            return present(rooms, lambda offset, limit: self.facts.matches(tuple(rooms), words, offset, limit))

        return self._read(read)

    def _read(self, query):
        self.work.open()
        try:
            result = query()
            self.work.commit()
            return result
        except Exception:
            self.work.rollback()
            raise
