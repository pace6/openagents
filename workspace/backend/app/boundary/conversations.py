"""Translate conversation-read results to the existing event response shape."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from inspect import iscoroutinefunction

from app.boundary.event_access import authorize_event
from app.business.conversations import AppendedMessage, ApprovedTarget, ConversationReadPort, Message
from app.business.deferred_routing import DeferredRoutingPort
from app.business.direct_chats import DirectChatPort, DmViewer
from app.business.direct_messages import DirectMessagePort, DirectMessageStaging
from app.business.room_messages import (
    RecordedNotice, RoomAddress, RoomFollowUps, RoomMessagePort, RoomMessageStaging, RoomPostMessage, WorkspaceAddress,
)
from app.business.room_list import RoomListPort
from app.business.room_post_rules import PrivateRoomPostRefused, require_message_target
from app.business.room_routing import HumanMentionRule


_binding: tuple[ConversationReadPort, Callable[..., AbstractContextManager]]
_direct_posts: tuple[DirectMessagePort, Callable[..., AbstractContextManager], Callable[..., AbstractContextManager]]
_room_posts: tuple[RoomMessagePort, Callable[..., AbstractContextManager]]
_room_follow_ups: RoomFollowUps
_deferred_routing: tuple[DeferredRoutingPort, Callable[..., Awaitable[None]]]
_staging: tuple[RoomMessageStaging, DirectMessageStaging, Callable[..., AbstractContextManager], Callable]
logger = logging.getLogger(__name__)


def bind_conversation_reads(operations: ConversationReadPort, open_scope: Callable[..., AbstractContextManager]):
    global _binding
    _binding = (operations, open_scope)


def bind_direct_messages(operations: DirectMessagePort, http_scope, hosted_scope):
    global _direct_posts
    _direct_posts = (operations, http_scope, hosted_scope)


def bind_room_messages(operations: RoomMessagePort, open_scope):
    global _room_posts
    _room_posts = (operations, open_scope)


def bind_message_staging(rooms: RoomMessageStaging, direct: DirectMessageStaging, direct_scope, schedule):
    global _staging
    _staging = rooms, direct, direct_scope, schedule


def _direct_message(event) -> Message:
    require_message_target(event.target)
    return Message(event.id, event.network, event.type, event.source, event.target,
                   event.timestamp, event.payload, event.metadata, event.visibility)


def _room_post(event) -> RoomPostMessage:
    # Refuse even if the operation would return a receipt or stage a preapproved post.
    require_message_target(event.target)
    address = RoomAddress(event.target) if event.target.startswith("channel/") else WorkspaceAddress(event.target)
    return RoomPostMessage(event.id, event.network, event.type, event.source, address,
                           event.timestamp, event.payload, event.metadata, event.visibility)


async def stage_produced_message(event, workspace, db, *, token=None, bearer=None, pinned=None, item=None,
                                 notices=None, stage_parent=None,
                                 mention_rule: HumanMentionRule = HumanMentionRule.ANYWHERE):
    from openagents.core.onm_mods import EventRejected
    from app.event_context import EventContext

    context = EventContext(network_id=str(workspace.id), agent_address=event.source,
                              db=db, workspace=workspace, token=token, bearer_token=bearer)
    if isinstance(pinned, RecordedNotice):
        # The guest decision already authorized this server-authored line.
        event.network = str(workspace.id)
    elif authorize_event(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    rooms, direct, direct_scope, schedule = _staging
    if event.target.startswith(("human:", "openagents:")):
        message = _direct_message(event)
        with direct_scope(db, event.network, parent_owns_commit=True, schedule=schedule):
            posted = await direct.stage_message(message, item=item,
                                                approved=pinned if isinstance(pinned, ApprovedTarget) else None)
    else:
        _, room_scope = _room_posts
        with room_scope(db, event.network, parent_owns_commit=True, schedule=schedule, token=token, bearer=bearer,
                        collect_notices=notices is not None):
            try:
                posted = await rooms.stage_message(_room_post(event), pinned, stage_parent=stage_parent,
                                                   mention_rule=mention_rule)
            except PrivateRoomPostRefused as exc:
                raise EventRejected("workspace_mod", str(exc)) from exc
    if notices is not None:
        notices.extend(posted.notices)
    saved = posted.message
    event.payload, event.metadata, event.timestamp = saved.payload, saved.metadata, saved.timestamp
    return event


def _require_async_effect_scheduler(run):
    if not iscoroutinefunction(run):
        raise TypeError("Room routing requires an async effect scheduler")


def bind_room_follow_ups(follow_ups: RoomFollowUps):
    global _room_follow_ups
    _room_follow_ups = follow_ups


def bind_deferred_routing(operation: DeferredRoutingPort, run):
    global _deferred_routing
    _require_async_effect_scheduler(run)
    _deferred_routing = (operation, run)


async def post_direct_event(event, context, *, key=None, item=None, schedule=None):
    """The entry of a message that names a person or an agent. A message names a room (post_room_event),
    a person or an agent; the event entry refuses a missing or unsupported destination before either.
    """
    operations, http_scope, _ = _direct_posts
    return await _invoke_direct_post(operations, http_scope, event, context, key=key, item=item, schedule=schedule)


async def post_hosted_direct_reply(event, context, *, item=None):
    """Accept a reply authored by the server runtime on its existing session."""
    if not event.target.startswith(("human:", "openagents:")):
        if item:
            event.metadata = {**event.metadata, "in_reply_to": item}
        return await post_hosted_room_reply(event, context)
    operations, _, hosted_scope = _direct_posts
    effects = []
    result = await _invoke_direct_post(operations, hosted_scope, event, context, item=item,
                                       schedule=effects.append, runtime_sender=event.source)
    # Successive hosted replies run their notification effects in order.
    for effect in effects:
        await asyncio.to_thread(effect)
    return _hosted_post(result)


async def _invoke_direct_post(operations: DirectMessagePort, open_scope, event, context, *,
                              key=None, item=None, **scope):
    """Authorize the event and translate it to the direct-message driving port."""
    from openagents.core.onm_mods import EventRejected

    if authorize_event(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    message = _direct_message(event)
    key = str(key) if key else None
    with open_scope(context.extra["db"], event.network, **scope):
        if item:
            return await operations.answer(item, message, key)
        return await operations.send_message(message, key)


async def post_room_event(event, context, *, key=None, item=None, schedule, runtime_sender=None):
    from openagents.core.onm_mods import EventRejected

    if authorize_event(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    operations, open_scope = _room_posts
    message = _room_post(event)
    extra = context.extra
    key = str(key) if key else None
    with open_scope(extra["db"], event.network, schedule=schedule,
                    token=extra.get("token"), bearer=extra.get("bearer_token"), runtime_sender=runtime_sender,
                    defer_routing=bool(extra.get("defer_routing")),
                    route_explicit_mentions=bool(extra.get("route_room_mentions"))):
        try:
            if item:
                return await operations.answer(item, message, key)
            return await operations.post_message(message, key)
        except PrivateRoomPostRefused as exc:
            raise EventRejected("workspace_mod", str(exc)) from exc


async def post_hosted_room_reply(event, context, *, item=None):
    effects = []
    result = await post_room_event(event, context, item=item, schedule=effects.append, runtime_sender=event.source)
    for effect in effects:
        await asyncio.to_thread(effect)
    return _hosted_post(result)


def _hosted_post(result):
    from app.boundary.watches import watch_follow_up
    from app.services.cloud_agent import HostedPost

    return HostedPost(result, watch_follow_up()) if isinstance(result, AppendedMessage) else result


async def route_room_completion(message):
    await _room_follow_ups.complete_room(message)


async def classify_task_post(message):
    await _room_follow_ups.classify_task_post(message)


async def route_deferred(workspace_id, message_id):
    operation, run = _deferred_routing
    try:
        await run(operation.route_deferred, workspace_id, message_id)
    except Exception:
        logger.exception("Deferred routing failed for %s", message_id)


@contextmanager
def conversation_reads(session, workspace_id, **scope) -> Iterator[ConversationReadPort]:
    operations, open_scope = _binding
    with open_scope(session, workspace_id, **scope):
        yield operations


_direct_chats: tuple[DirectChatPort, Callable[..., AbstractContextManager]]


def bind_direct_chats(operations: DirectChatPort, open_scope: Callable[..., AbstractContextManager]):
    global _direct_chats
    _direct_chats = (operations, open_scope)


@contextmanager
def direct_chats(session, workspace_id) -> Iterator[DirectChatPort]:
    operations, open_scope = _direct_chats
    with open_scope(session, workspace_id):
        yield operations


_room_list: tuple[RoomListPort, Callable[..., AbstractContextManager]]


def bind_room_list(operations: RoomListPort, open_scope: Callable[..., AbstractContextManager]):
    global _room_list
    _room_list = (operations, open_scope)


@contextmanager
def room_list(session, workspace_id) -> Iterator[RoomListPort]:
    operations, open_scope = _room_list
    with open_scope(session, workspace_id):
        yield operations


def dm_viewer(viewer) -> DmViewer:
    """The viewer's own DM addresses, worked out as the event reads do, and
    the signed-in person the read markers and preferences belong to."""
    from app.services.event_store import _dm_addresses
    from app.services.read_state import person_email

    addresses = _dm_addresses(viewer)
    return DmViewer(tuple(addresses) if addresses is not None else None, person_email(viewer))


def file_context_for(db, cfg, fields: dict) -> str:
    from app.boundary.bot_resource_access import message_files
    from app.services.bot_files import files_note

    return files_note(cfg, fields, message_files(db, cfg, fields))


def knowledge_context_for(db, workspace_id: str, agent_name: str, message: str, *, titles_only: bool = False) -> str:
    """Prepare the Knowledge that this bot may see with a message."""
    from app.boundary.knowledge import knowledge_reads

    with knowledge_reads(db, workspace_id) as knowledge:
        return knowledge.wake_context(agent_name, message, titles_only=titles_only)
