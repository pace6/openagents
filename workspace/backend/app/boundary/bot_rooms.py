"""Present the bot room operations as text pages for the tool protocols."""

import time
from collections.abc import Callable
from contextlib import AbstractContextManager

from fastapi import HTTPException

from app.boundary.conversations import conversation_reads
from app.business.bot_room_reads import BotRoomReadPort
from app.business.bot_tools import BotToolActor
from app.business.conversations import AssistantHistory, AssistantTextPage
from app.services import virtual_rooms
from app.services.access_model import Principal
from app.services.bot_paging import Group, InvalidCursor, Page, batches
from app.services.bot_rooms import message_line


_binding: tuple[BotRoomReadPort, Callable[..., AbstractContextManager]]


def bind_bot_room_reads(reads: BotRoomReadPort, open_scope: Callable[..., AbstractContextManager]) -> None:
    global _binding
    _binding = reads, open_scope


def _text(text: str, *, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _activity(reads, bot, asker, args):
    try:
        hours = max(1, min(168, int(args.get("hours") or 24)))
    except (TypeError, ValueError):
        hours = 24

    def present(fetch):
        page = Page.open(args, "activity", bot.workspace_id, bot.agent_name, asker, hours,
                         snapshot=int(time.time() * 1000))

        def items():
            for item in fetch(page.snapshot, page.offset):
                name = item.room.name
                label = item.room.title or name
                if not item.count:
                    yield f"Quiet in that time: #{label} (room {name})"
                    continue
                suffix = " (last 4; use workspace_read_room for the rest)" if item.count > 4 else ""
                yield Group(f"#{label} ({item.count} messages) (room {name}){suffix}",
                            tuple(message_line(row) for row in item.recent))

        return page.render(items(), header=f"Room activity in the last {hours} hours, newest room first (ICT).",
                           remaining="rooms")

    text = reads.activity(bot, asker, hours, present)
    return _text(text if text is not None else "You are in no room the person asking may see.")


def _room(reads, bot, asker, args):
    wanted = (args.get("room") if isinstance(args.get("room"), str) else "").strip().lstrip("#").casefold()
    try:
        limit = max(1, int(args.get("limit") or 40))
    except (TypeError, ValueError):
        limit = 40

    def present(room, fetch):
        name = room.title or room.name
        page = Page.open(args, "room", bot.workspace_id, bot.agent_name, asker, room.name, limit)
        return page.render((message_line(row) for row in batches(fetch, page.offset)),
                           header=f"#{name} (room {room.name}), oldest first on this page (ICT).",
                           remaining="older messages", limit=limit, reverse=True, empty=f"#{name}: nothing said yet.")

    result = reads.read(bot, asker, wanted, present)
    if isinstance(result, str):
        return _text(result)
    names = ", ".join(f"#{room.title or room.name}" for room in result[:30]) or "none"
    return _text(f"Not a room you are in that the person asking may see. Your rooms: {names}.", error=True)


def _search(reads, bot, asker, args):
    query = (args.get("query") if isinstance(args.get("query"), str) else "").strip()
    if len(query) < 2:
        return _text("Give a word or two to look for.", error=True)

    def present(rooms, fetch):
        page = Page.open(args, "room-search", bot.workspace_id, bot.agent_name, asker, query)

        def lines():
            for row in batches(fetch, page.offset):
                name = row.target.removeprefix("channel/")
                yield f"#{rooms[name].title or name} (room {name})\n{message_line(row)}"

        return page.render(lines(), header="Matches in your rooms, newest first (ICT).",
                           remaining="older matches", empty=f'Nothing in your rooms says "{query}".')

    return _text(reads.search(bot, asker, tuple(query.split()), present))


def read_assistant_room(db, bot, name: str, args: dict, *, tail="") -> str:
    viewer = Principal("agent", agent_name=bot.agent_name)
    before = max(0, min(100, int(args.get("before", virtual_rooms.CONTEXT_BEFORE))))
    after = max(0, min(100, int(args.get("after", virtual_rooms.CONTEXT_AFTER))))
    page = Page.open(args, "virtual-thread" if tail else "virtual-room", bot.workspace_id, bot.agent_name,
                     name, before, after)

    def present(history):
        note = history.private_note
        lines = ["The private note from your owner:\n" + message_line(note)]
        lines.extend(message_line(row) for row in reversed(history.rows) if row.id != note.id)
        return page.render(lines[page.offset:], remaining="messages around the note", reverse=True, tail=tail)

    with conversation_reads(db, bot.workspace_id, viewer=viewer) as reads:
        text = reads.read_room(AssistantHistory(name, before, after), assistant_page=AssistantTextPage(page.offset),
                               present=present)
    if text is None:
        raise HTTPException(404, "Room no longer exists.")
    return text


def call_room_tool(db, name: str, bot: BotToolActor, fields: dict, args: dict) -> dict:
    asker = fields.get("s") if isinstance(fields.get("s"), str) else ""
    if name == "workspace_read_room":
        requested = args.get("room")
        target = "channel/" + requested.removeprefix("channel/") if isinstance(requested, str) else fields.get("c")
        if virtual_rooms.is_virtual_target(target):
            try:
                return _text(read_assistant_room(db, bot, target.removeprefix("channel/"), args))
            except InvalidCursor as exc:
                return _text(str(exc), error=True)
            except (TypeError, ValueError):
                return _text("Before and after must be integers.", error=True)
            except HTTPException as exc:
                return _text(str(exc.detail), error=True)

    reads, open_scope = _binding
    try:
        with open_scope(db, bot.workspace_id):
            if name == "workspace_room_activity":
                return _activity(reads, bot, asker, args)
            if name == "workspace_read_room":
                return _room(reads, bot, asker, args)
            return _search(reads, bot, asker, args)
    except InvalidCursor as exc:
        return _text(str(exc), error=True)
