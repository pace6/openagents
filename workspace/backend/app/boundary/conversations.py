"""Translate conversation-read results to the existing event response shape."""

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from functools import partial

from app.business.conversations import ConversationReadPort, Message
from app.business.deferred_routing import DeferredRoutingPort
from app.business.direct_messages import DirectMessagePort
from app.business.room_completion import RoomCompletionPort
from app.business.room_messages import RoomMessagePort
from app.business.task_progress import TaskProgressPort
from app.services.event_delivery import publish_notices


_binding: tuple[ConversationReadPort, Callable[..., AbstractContextManager]]
_direct_posts: tuple[DirectMessagePort, Callable[..., AbstractContextManager], Callable[..., AbstractContextManager]]
_room_posts: tuple[RoomMessagePort, Callable[..., AbstractContextManager]]
_room_completion: tuple[RoomCompletionPort, Callable[..., AbstractContextManager]]
_task_progress: tuple[TaskProgressPort, Callable[..., AbstractContextManager]]
_deferred_routing: tuple[DeferredRoutingPort, Callable[..., AbstractContextManager]]
_legacy_writes = None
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


def bind_room_completion(operation: RoomCompletionPort, open_scope):
    global _room_completion
    _room_completion = (operation, open_scope)


def bind_task_progress(operation: TaskProgressPort, open_scope):
    global _task_progress
    _task_progress = (operation, open_scope)


def bind_deferred_routing(operation: DeferredRoutingPort, open_scope):
    global _deferred_routing
    _deferred_routing = (operation, open_scope)


def bind_legacy_message_writes(work, messages):
    global _legacy_writes
    _legacy_writes = (work, messages)


async def post_direct_event(event, context, *, key=None, item=None, schedule=None):
    operations, http_scope, _ = _direct_posts
    return await _invoke_direct_post(operations, http_scope, event, context, key=key, item=item, schedule=schedule)


async def post_hosted_direct_reply(event, context, *, item=None):
    """Accept a reply authored by the server runtime on its existing session."""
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
    message = Message(event.id, event.network, event.type, event.source, event.target,
                      event.timestamp, event.payload, event.metadata, event.visibility)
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
    operation, open_scope = _room_completion
    result = await asyncio.to_thread(_run_room_operation, operation.route_completion, open_scope, message)
    if result and result.assignment:
        from app.services.cloud_agent import invoke_cloud_agents
        from app.services.event_delivery import event_payload

        await invoke_cloud_agents(message.network_id, event_payload(result.assignment))


async def classify_task_post(message):
    operation, open_scope = _task_progress
    try:
        await asyncio.to_thread(_run_room_operation, operation.classify_post, open_scope, message)
    except Exception:
        logger.exception("Kanban task progress hook failed for %s", message.id)


def _run_room_operation(operation, open_scope, message):
    effects = []
    with open_scope(message.network_id, schedule=effects.append):
        result = asyncio.run(operation(message))
    for effect in effects:
        effect()
    return result


def route_deferred(workspace_id, message_id):
    from app.services.cloud_agent import _run_cloud_invocation
    from app.services.event_delivery import event_payload

    operation, open_scope = _deferred_routing
    effects = []
    try:
        with open_scope(workspace_id, schedule=effects.append):
            result = asyncio.run(operation.route_deferred(message_id))
        for effect in effects:
            effect()
        if result and result.assignment:
            _run_cloud_invocation(workspace_id, event_payload(result.assignment.message))
    except Exception:
        logger.exception("Deferred routing failed for %s", message_id)


@contextmanager
def conversation_reads(session, workspace_id, **scope) -> Iterator[ConversationReadPort]:
    operations, open_scope = _binding
    with open_scope(session, workspace_id, **scope):
        yield operations


@contextmanager
def conversation_writes(session, workspace_id, **scope):
    _, open_scope = _binding
    with open_scope(session, workspace_id, **scope):
        yield _legacy_writes


def append_for_caller(session, message, notice_output=None):
    with conversation_writes(session, message.network_id) as (work, messages):
        appended = messages.append(message)
        if notice_output is not None:
            notice_output.extend(appended.notices)
        elif appended.notices:
            # This caller uses polling for posts and publishes only notices to the feed.
            work.after_caller_commit(partial(publish_notices, message.network_id, appended.notices))
        return appended.message
