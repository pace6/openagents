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
    # [DRIVEN-PORT]: BotRoomReadFacts.rooms(bot, requester, *, bot_self)
    def rooms(self, bot: BotToolActor, requester: str, *, bot_self: bool) -> tuple[BotRoomName, ...]:
        """Concept: the rooms a bot is in and their chat, as a bot tool reads them.
        Contract: returns the bot's active non-DM memberships. When another person or bot asks, it uses
        their current Access rights: it returns none when the requester cannot be resolved or is a person
        without a Workspace role, and otherwise only the rooms the requester may see. It reads in the
        operation's unit of work and takes no lock.
        Not guaranteed: that a room stays visible to the requester after the read.
        """

    # [DRIVEN-PORT]: BotRoomReadFacts.activity(rooms, since)
    def activity(self, rooms: tuple[str, ...], since: int) -> Iterable[tuple[str, int]]:
        """Concept: the rooms a bot is in and their chat, as a bot tool reads them.
        Contract: returns each of the given rooms that has chat since the cutoff, with its count. Chat
        leaves out routing copies and recalled messages. No lock.
        """

    # [DRIVEN-PORT]: BotRoomReadFacts.recent(room, since, limit)
    def recent(self, room: str, since: int, limit: int) -> Iterable[Message]:
        """Concept: the rooms a bot is in and their chat, as a bot tool reads them.
        Contract: returns a room's chat since the cutoff, up to the limit. Chat leaves out routing copies
        and recalled messages. No lock.
        """

    # [DRIVEN-PORT]: BotRoomReadFacts.matches(rooms, words, offset, limit)
    def matches(self, rooms: tuple[str, ...], words: tuple[str, ...], offset: int, limit: int) -> Iterable[Message]:
        """Concept: the rooms a bot is in and their chat, as a bot tool reads them.
        Contract: returns the latest chat in the given rooms that contains the words, by offset and limit.
        Chat leaves out routing copies and recalled messages. No lock.
        """


class BotRoomReadPort(Protocol):
    # [DRIVING-PORT]: BotRoomReadPort.read(bot, asker, name, present)
    def read(self, bot: BotToolActor, asker: str, name: str,
             present: Callable[[BotRoomName, RoomMessages], T]) -> T | tuple[BotRoomName, ...]:
        """Use case: R5.3.
        Concept: a room's chat, read by a bot for itself or for the one who asked it.
        Contract: in one unit of work, finds the room named by name or title among the bot's rooms the
        asker may see (for the bot itself, its active rooms other than DMs; for another asker, only the
        bot's active rooms that asker may see) and returns what `present` makes of it and of a reader of its latest history by
        offset and limit. `present` runs inside the unit of work. It returns the rooms themselves when none
        matches.
        """

    # [DRIVING-PORT]: BotRoomReadPort.activity(bot, asker, hours, present)
    def activity(self, bot: BotToolActor, asker: str, hours: int,
                 present: Callable[[Callable[[int, int], Iterator[ActivityItem]]], T]) -> T | None:
        """Use case: R5.3.
        Concept: recent activity in the rooms a bot is in.
        Contract: in one unit of work, returns what `present` makes of a reader that yields, for a snapshot
        time and an offset, each of the bot's rooms the asker may see with its chat count in the last
        `hours` and up to four of its recent messages, oldest first; active rooms come first, then quiet
        ones by name. It returns None when there is no such room.
        """

    # [DRIVING-PORT]: BotRoomReadPort.search(bot, asker, words, present)
    def search(self, bot: BotToolActor, asker: str, words: tuple[str, ...],
               present: Callable[[dict[str, BotRoomName], RoomMessages], T]) -> T:
        """Use case: R5.3.
        Concept: a search of the chat in the rooms a bot is in.
        Contract: in one unit of work, returns what `present` makes of the bot's rooms the asker may see,
        by name, and of a reader of the latest chat in them that contains the words, by offset and limit.
        """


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
