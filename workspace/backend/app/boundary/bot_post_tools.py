"""Translate Grok, Dots and hosted post-tool inputs to owned operations."""

from collections.abc import Callable
from contextlib import AbstractContextManager

from app.business.bot_posts import BotAnswerTarget, BotPostPort, BotPostReceipt, peer_label, room_label
from app.business.bot_tools import BotChoiceRefused, BotToolActor, choose_owned_bot
from app.services import grokbot_agent as grok
from app.services.bot_paging import InvalidCursor, Page


_binding: tuple[BotPostPort, Callable[..., AbstractContextManager]]


def bind_bot_posts(posts: BotPostPort, open_scope: Callable[..., AbstractContextManager]) -> None:
    global _binding
    _binding = posts, open_scope


def _actor(cfg, owner: str | None) -> BotToolActor:
    return BotToolActor(cfg.id, str(cfg.workspace_id), cfg.agent_name, owner)


def _string(raw) -> str:
    return raw.strip() if isinstance(raw, str) else ""


def _name(raw) -> str:
    return _string(raw).lstrip("@").lower()


def _owner_bot(db, link, provider, wanted) -> BotToolActor | BotPostReceipt:
    bots = [_actor(cfg, link.owner) for cfg in grok.agents_of(db, link, provider)]
    name = _name(wanted)
    selected = choose_owned_bot([bot.agent_name for bot in bots], name)
    if isinstance(selected, str):
        return next(bot for bot in bots if bot.agent_name == selected)
    if selected is BotChoiceRefused.NO_BOTS:
        return BotPostReceipt("You have no bot of this kind in the team.", True)
    names = ", ".join("@" + bot.agent_name for bot in bots)
    if selected is BotChoiceRefused.UNKNOWN_NAME:
        return BotPostReceipt(f"No bot of yours is called @{name}. Yours: {names}.", True)
    return BotPostReceipt(f"Name the bot: {names}.", True)


def _result(receipt: BotPostReceipt) -> dict:
    return grok._tool_text(receipt.text, error=receipt.error)


def resolve_context(db, link, provider, name, args, by_reference):
    reference = args.get("reference")
    if isinstance(reference, str) and reference.strip():
        found = by_reference(db, link, reference)
        if found:
            cfg, fields = found
            return _actor(cfg, link.owner), fields
        return BotPostReceipt("This reference is not yours or has expired. Call again without it: name yourself (bot) "
                              "and the room, or the message you answer.", True)

    bot = _owner_bot(db, link, provider, args.get("bot"))
    if isinstance(bot, BotPostReceipt):
        return bot
    return resolve_free_context(db, bot, name, args)


def resolve_free_context(db, bot: BotToolActor, name: str, args: dict):
    """The bot with the room, message or DM its call names, or a refusal."""
    person = _string(args.get("person"))
    if person and name != "workspace_read_thread":
        return BotPostReceipt("person works with workspace_read_thread and workspace_post_message. To write to "
                              "someone, use workspace_post_message.", True)
    posts, open_scope = _binding
    with open_scope(db, bot.workspace_id):
        context = posts.free_context(bot, _string(args.get("room")), _string(args.get("message")), person=person,
                                     needs_room=name in {"workspace_read_thread", "workspace_post_reply",
                                                        "workspace_request_approval"})
    if isinstance(context, BotPostReceipt):
        return context
    fields = {"a": bot.id, "c": context.address, "s": context.asker, "d": 0, "free": True}
    if context.message is not None:
        fields.update(e=context.message.id, ts=context.message.timestamp)
    if context.address.startswith("openagents:"):
        fields.update(since=context.since, held=context.held)
    if context.peer is not None:
        fields.update(p=("@" if context.peer.bot else "") + context.peer.id, n=peer_label(context.peer))
    return bot, fields


async def call_free_post_tool(db, name, link, provider, args, by_reference) -> dict:
    reference = args.get("reference") if name == "workspace_post_message" else None
    message_id, depth = None, 0
    if reference:
        found = by_reference(db, link, reference)
        if not found:
            return grok._tool_text("This wake reference is invalid or expired.", error=True)
        cfg, fields = found
        bot = _actor(cfg, link.owner)
        wanted = args.get("bot")
        if wanted and _name(wanted) != bot.agent_name.lower():
            return grok._tool_text("This wake reference belongs to a different bot.", error=True)
        message_id = fields.get("e")
        if _string(args.get("person")):
            # Bots that write to each other directly carry the run's depth, which ends the chain. A mention in
            # a room starts a new request (depth 0), as it did.
            depth = int(fields.get("d") or 0)
    else:
        bot = _owner_bot(db, link, provider, args.get("bot"))
        if isinstance(bot, BotPostReceipt):
            return _result(bot)
    return await run_post_tool(db, name, bot, args, message_id=message_id, depth=depth)


async def run_post_tool(db, name: str, bot: BotToolActor, args: dict, *, message_id=None, depth: int = 0) -> dict:
    """One of bot_post.TOOLS for a bot whose credential the entry has checked."""
    posts, open_scope = _binding
    with open_scope(db, bot.workspace_id):
        if name == "workspace_list_rooms":
            rooms = posts.list_rooms(bot)
            try:
                page = Page.open(args, "room-list", bot.workspace_id, bot.agent_name)
            except InvalidCursor as exc:
                return grok._tool_text(str(exc), error=True)
            return grok._tool_text(page.render(("- " + room_label(room) for room in rooms[page.offset:]),
                                   header="Your rooms:", remaining="rooms",
                                   empty="You are in no room yet. Someone in the team adds you to one."))
        if name == "workspace_list_people":
            people = posts.list_people(bot)
            try:
                page = Page.open(args, "people-list", bot.workspace_id, bot.agent_name)
            except InvalidCursor as exc:
                return grok._tool_text(str(exc), error=True)
            return grok._tool_text(page.render(("- " + peer_label(peer) for peer in people[page.offset:]),
                                   header="Who you can write to:", remaining="people",
                                   empty="There is no one else in the team yet."))
        return _result(await posts.post(bot, _string(args.get("room")), _string(args.get("text")), args.get("files"),
                                        _string(args.get("key")), message_id, person=_string(args.get("person")),
                                        depth=depth))


async def reply_to_tool_message(db, bot: BotToolActor, fields: dict, args: dict) -> dict:
    target = BotAnswerTarget(fields["c"], fields.get("s"), fields.get("e"), int(fields.get("d") or 0))
    posts, open_scope = _binding
    with open_scope(db, bot.workspace_id):
        return _result(await posts.reply(bot, target, _string(args.get("text")), args.get("files")))
