"""Resolve a bot's free tool context and post its messages or replies."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from app.business.bot_tools import (
    AmbiguousRoomTitle, BotRoomName, BotToolActor, MissingRoomName, RoomNotJoined, bot_tool_mention_targets,
    calls_all_bots, choose_posting_room,
)
from app.business.conversations import Message, UnitOfWork
from app.business.files import FileRejected, FilesPort, StoredFile
from app.business.room_names import is_assistant_room
from app.business.shared_facts import Messages, Room, Rooms


NO_REPLY = "NO_REPLY"


def is_no_reply(text: str | None) -> bool:
    return isinstance(text, str) and text.strip() == NO_REPLY


@dataclass(frozen=True)
class BotAnswerTarget:
    address: str
    asker: str | None
    message_id: str | None
    depth: int


@dataclass(frozen=True)
class BotFreeContext:
    address: str
    asker: str
    message: Message | None = None


@dataclass(frozen=True)
class BotPostReceipt:
    text: str
    error: bool = False


@dataclass(frozen=True)
class BotPostDelivery:
    bot: BotToolActor
    target: BotAnswerTarget
    content: str
    files: Sequence[StoredFile]
    targets: list[str] | None
    room_mentions: bool
    retry_key: str = ""


class BotPostRefused(ValueError):
    pass


class BotPostingFacts(Protocol):
    def joined_rooms(self, bot: BotToolActor) -> Sequence[Room]: ...

    def members(self, room: Room) -> Sequence[str]: ...

    def assistant_note_message(self, bot: BotToolActor, message_id: str) -> Message | None:
        """Find the matching note message in a live assistant room in this workspace."""
        ...

    def used_key(self, bot: BotToolActor, target: str, key: str, since: int, limit: int) -> bool: ...

    def assistant_note(self, bot: BotToolActor, room: str) -> tuple[str, str] | None: ...


class BotContact(Protocol):
    def touch(self, bot: BotToolActor) -> None:
        """Commit provider contact at the current entry point, independently of a post."""
        ...


class BotPostRuntime(Protocol):
    async def post(self, delivery: BotPostDelivery, *, reply: bool) -> None:
        """Use the existing hosted Room/DM write and follow-ups, including its quiet guard refusal."""
        ...


class BotPostPort(Protocol):
    def list_rooms(self, bot: BotToolActor) -> Sequence[Room]: ...

    def free_context(self, bot: BotToolActor, room: str, message: str, *, needs_room: bool) -> BotFreeContext | BotPostReceipt: ...

    async def post(self, bot: BotToolActor, room: str, text: str, files: object, key: str,
                   message_id: str | None) -> BotPostReceipt: ...

    async def reply(self, bot: BotToolActor, target: BotAnswerTarget, text: str, files: object) -> BotPostReceipt: ...


def room_label(room: BotRoomName | Room) -> str:
    return f"#{room.title} ({room.name})" if room.title else f"#{room.name}"


def _select(rooms: Sequence[Room], name: str) -> Room | BotPostReceipt:
    match choose_posting_room(rooms, name):
        case Room() as room:
            return room
        case MissingRoomName():
            return BotPostReceipt("Name the room.", True)
        case AmbiguousRoomTitle(names):
            return BotPostReceipt("More than one room has that title; name one: " + ", ".join(names) + ".", True)
        case RoomNotJoined(wanted):
            labels = ", ".join(room_label(room) for room in rooms) or "none"
            return BotPostReceipt(f"You are not in a room called {wanted}. Your rooms: {labels}.", True)


def _text(text: str) -> str:
    return text[:16000] + "\n\n(cut at 16,000 characters)" if len(text) > 16000 else text


def _posted(destination: str, attached: Sequence[StoredFile]) -> BotPostReceipt:
    suffix = f" with {len(attached)} file{'s' if len(attached) != 1 else ''}" if attached else ""
    return BotPostReceipt(f"Posted in {destination}{suffix}.")


class BotPosts:
    def __init__(self, work: UnitOfWork, facts: BotPostingFacts, contact: BotContact, runtime: BotPostRuntime,
                 files: FilesPort, now: Callable[[], int], rooms: Rooms, messages: Messages):
        self.work = work
        self.facts = facts
        self.contact = contact
        self.runtime = runtime
        self.files = files
        self.now = now
        self.rooms = rooms
        self.messages = messages

    def list_rooms(self, bot: BotToolActor) -> Sequence[Room]:
        return self._read(self.facts.joined_rooms, bot)

    def free_context(self, bot: BotToolActor, room: str, message: str, *, needs_room: bool) -> BotFreeContext | BotPostReceipt:
        return self._read(self._free_context, bot, room, message, needs_room)

    def _free_context(self, bot, room, message, needs_room):
        asker = f"openagents:{bot.agent_name}"
        if message:
            found = self.messages.get(message)
            if found is None:
                found = self.facts.assistant_note_message(bot, message)
            missing = BotPostReceipt("No message with that id in a room you are in.", True)
            if found is None or found.type != "workspace.message.posted" or not found.target.startswith("channel/"):
                return missing
            name = found.target.removeprefix("channel/")
            if is_assistant_room(name):
                owner = self._assistant_note_owner(bot, name)
                if owner is None:
                    return missing
                asker = f"human:{owner}"
            elif self._joined_room(bot, name) is None:
                return missing
            else:
                asker = found.source or asker
            context = BotFreeContext(found.target, asker, found)
        elif room:
            name = room.strip().removeprefix("channel/").lstrip("#").strip()
            if is_assistant_room(name):
                owner = self._assistant_note_owner(bot, name)
                if owner is None:
                    return BotPostReceipt("Room no longer exists.", True)
                context = BotFreeContext(f"channel/{name}", f"human:{owner}")
            else:
                selected = _select(self.facts.joined_rooms(bot), room)
                if isinstance(selected, BotPostReceipt):
                    return selected
                context = BotFreeContext(f"channel/{selected.name}", asker)
        elif needs_room:
            return BotPostReceipt("Name the room, or the message you answer, or pass the wake's reference.", True)
        else:
            context = BotFreeContext("", asker)
        self.contact.touch(bot)
        return context

    def _joined_room(self, bot: BotToolActor, name: str) -> Room | None:
        room = self.rooms.room(name)
        return room if room is not None and room.status == "active" and bot.agent_name in room.agents else None

    def _assistant_note_owner(self, bot: BotToolActor, name: str) -> str | None:
        """Return the owner of a live assistant note addressed to this bot."""
        note = self.facts.assistant_note(bot, name)
        return note[1] if note is not None and note[0] == bot.agent_name else None

    async def post(self, bot, room, text, files, key, message_id):
        self.work.open()
        try:
            result = await self._post(bot, room, text, files, key, message_id)
            self.work.commit()
            return result
        except Exception:
            self.work.rollback()
            raise

    async def _post(self, bot, room, text, files, key, message_id):
        selected = _select(self.facts.joined_rooms(bot), room)
        if isinstance(selected, BotPostReceipt):
            return selected
        if not text and not files:
            return BotPostReceipt("Nothing to post: text is empty.", True)
        text, key = _text(text), key[:200]
        address = f"channel/{selected.name}"
        label = room_label(selected)
        if key and self.facts.used_key(bot, address, key, self.now() - 24 * 3600 * 1000, 500):
            return BotPostReceipt(f"Already posted in {label} with this key; not posted again.")
        try:
            attached = self.files.post_attachments(bot.agent_name, bot.owner_email, files, selected, None)
        except FileRejected as exc:
            return BotPostReceipt(f"Refused: {exc.message}", True)
        targets = bot_tool_mention_targets(self.facts.members(selected), bot.agent_name, text)
        await self.runtime.post(BotPostDelivery(
            bot, BotAnswerTarget(address, None, message_id, 0), text or ", ".join(file.filename for file in attached),
            attached, targets, True, key,
        ), reply=False)
        self.contact.touch(bot)
        return _posted(label, attached)

    async def reply(self, bot, target, text, files):
        self.work.open()
        try:
            result = await self._reply(bot, target, text, files)
            self.work.commit()
            return result
        except Exception:
            self.work.rollback()
            raise

    async def _reply(self, bot, target, text, files):
        if not text and not files:
            return BotPostReceipt("Nothing to post: text is empty.", True)
        text = _text(text)
        channel = target.address.startswith("channel/")
        name = target.address.removeprefix("channel/")
        virtual = channel and is_assistant_room(name)
        room = self._joined_room(bot, name) if channel and not virtual else None
        attached = []
        if files:
            if channel and not virtual and room is None:
                return BotPostReceipt("Refused: you are not in this room, so you cannot post files in it.", True)
            asker = target.asker
            if virtual:
                note = self.facts.assistant_note(bot, name)
                if note is None or note[0] != bot.agent_name:
                    return BotPostReceipt("Room no longer exists.", True)
                asker = f"human:{note[1]}"
            try:
                attached = self.files.post_attachments(bot.agent_name, bot.owner_email, files, room, asker)
            except FileRejected as exc:
                return BotPostReceipt(f"Refused: {exc.message}", True)
        called = bot_tool_mention_targets(self.facts.members(room), bot.agent_name, text) if room else None
        if called and not calls_all_bots(text):
            target = BotAnswerTarget(target.address, target.asker, target.message_id, 0)
        try:
            await self.runtime.post(BotPostDelivery(
                bot, target, text or ", ".join(file.filename for file in attached), attached, called, room is not None,
            ), reply=True)
        except BotPostRefused as exc:
            return BotPostReceipt(str(exc), True)
        if virtual and is_no_reply(text) and not attached:
            return BotPostReceipt("Recorded that no reply was needed.")
        return _posted("your DM with the owner" if virtual else "the thread", attached)

    def _read(self, operation, *args):
        self.work.open()
        try:
            result = operation(*args)
            self.work.commit()
            return result
        except Exception:
            self.work.rollback()
            raise
