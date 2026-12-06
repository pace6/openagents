"""Translate conversation-read results to the existing event response shape."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from inspect import iscoroutinefunction

from app.business.conversations import ApprovedTarget, ConversationReadPort, Message
from app.business.deferred_routing import DeferredRoutingPort
from app.business.direct_messages import DirectMessagePort, DirectMessageStaging
from app.business.room_completion import RoomCompletionPort
from app.business.room_messages import (
    RecordedNotice, RoomAddress, RoomMessagePort, RoomMessageStaging, RoomPostMessage, WorkspaceAddress,
)
from app.business.task_progress import TaskProgressPort


_binding: tuple[ConversationReadPort, Callable[..., AbstractContextManager]]
_direct_posts: tuple[DirectMessagePort, Callable[..., AbstractContextManager], Callable[..., AbstractContextManager]]
_room_posts: tuple[RoomMessagePort, Callable[..., AbstractContextManager]]
_room_completion: tuple[RoomCompletionPort, Callable[..., Awaitable[None]]]
_task_progress: tuple[TaskProgressPort, Callable[..., AbstractContextManager]]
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


def _room_post(event) -> RoomPostMessage:
    address = RoomAddress(event.target) if event.target.startswith("channel/") else WorkspaceAddress(event.target)
    return RoomPostMessage(event.id, event.network, event.type, event.source, address,
                           event.timestamp, event.payload, event.metadata, event.visibility)


async def stage_produced_message(event, workspace, db, *, token=None, bearer=None, pinned=None, item=None,
                                 notices=None, stage_parent=None):
    from openagents.core.onm_mods import EventRejected, PipelineContext
    from app.mods.auth import AuthMod

    context = PipelineContext(network_id=str(workspace.id), agent_address=event.source,
                              db=db, workspace=workspace, token=token, bearer_token=bearer)
    if isinstance(pinned, RecordedNotice):
        # The guest decision already authorized this server-authored line.
        event.network = str(workspace.id)
    elif await AuthMod().process(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    rooms, direct, direct_scope, schedule = _staging
    if event.target.startswith(("human:", "openagents:")):
        message = Message(event.id, event.network, event.type, event.source, event.target,
                          event.timestamp, event.payload, event.metadata, event.visibility)
        with direct_scope(db, event.network, parent_owns_commit=True, schedule=schedule):
            posted = await direct.stage_message(message, item=item,
                                                approved=pinned if isinstance(pinned, ApprovedTarget) else None)
    else:
        _, room_scope = _room_posts
        with room_scope(db, event.network, parent_owns_commit=True, schedule=schedule, token=token, bearer=bearer,
                        collect_notices=notices is not None):
            posted = await rooms.stage_message(_room_post(event), pinned, stage_parent=stage_parent)
    if notices is not None:
        notices.extend(posted.notices)
    saved = posted.message
    event.payload, event.metadata, event.timestamp = saved.payload, saved.metadata, saved.timestamp
    return event


def _require_async_effect_scheduler(run):
    if not iscoroutinefunction(run):
        raise TypeError("Room routing requires an async effect scheduler")


def bind_room_completion(operation: RoomCompletionPort, run):
    global _room_completion
    _require_async_effect_scheduler(run)
    _room_completion = (operation, run)


def bind_task_progress(operation: TaskProgressPort, open_scope):
    global _task_progress
    _task_progress = (operation, open_scope)


def bind_deferred_routing(operation: DeferredRoutingPort, run):
    global _deferred_routing
    _require_async_effect_scheduler(run)
    _deferred_routing = (operation, run)


async def post_direct_event(event, context, *, key=None, item=None, schedule=None):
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
    return result


async def _invoke_direct_post(operations: DirectMessagePort, open_scope, event, context, *,
                              key=None, item=None, **scope):
    """Authorize the event and translate it to the direct-message driving port."""
    from openagents.core.onm_mods import EventRejected
    from app.mods.auth import AuthMod

    if await AuthMod().process(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    message = Message(event.id, event.network, event.type, event.source, event.target,
                      event.timestamp, event.payload, event.metadata, event.visibility)
    key = str(key) if key else None
    with open_scope(context.extra["db"], event.network, **scope):
        if item:
            return await operations.answer(item, message, key)
        return await operations.send_message(message, key)


async def post_room_event(event, context, *, key=None, item=None, schedule, runtime_sender=None):
    from openagents.core.onm_mods import EventRejected
    from app.mods.auth import AuthMod

    if await AuthMod().process(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    operations, open_scope = _room_posts
    message = _room_post(event)
    extra = context.extra
    key = str(key) if key else None
    with open_scope(extra["db"], event.network, schedule=schedule,
                    token=extra.get("token"), bearer=extra.get("bearer_token"), runtime_sender=runtime_sender,
                    defer_routing=bool(extra.get("defer_routing")),
                    route_explicit_mentions=bool(extra.get("route_room_mentions"))):
        if item:
            return await operations.answer(item, message, key)
        return await operations.post_message(message, key)


async def post_hosted_room_reply(event, context, *, item=None):
    effects = []
    result = await post_room_event(event, context, item=item, schedule=effects.append, runtime_sender=event.source)
    for effect in effects:
        await asyncio.to_thread(effect)
    return result


async def route_room_completion(message):
    operation, run = _room_completion
    try:
        await run(operation.route_completion, message.network_id, message)
    except Exception:
        logger.exception("Completion routing failed for %s", message.id)


async def classify_task_post(message):
    operation, open_scope = _task_progress
    try:
        await run_with_async_effects(open_scope, operation.classify_post, message.network_id, message)
    except Exception:
        logger.exception("Kanban task progress hook failed for %s", message.id)


async def run_with_async_effects(open_scope, operation, workspace_id, request):
    def commit():
        effects = []
        with open_scope(workspace_id, schedule=effects.append):
            asyncio.run(operation(request))
        return effects

    for effect in await asyncio.to_thread(commit):
        if iscoroutinefunction(effect):
            await effect()
        else:
            await asyncio.to_thread(effect)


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
