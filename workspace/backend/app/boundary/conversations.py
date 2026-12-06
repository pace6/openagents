"""Translate conversation-read results to the existing event response shape."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from functools import partial

from app.business.conversations import ConversationReadPort, Message
from app.business.direct_messages import DirectMessagePort
from app.services.event_delivery import publish_notices


_binding: tuple[ConversationReadPort, Callable[..., AbstractContextManager]]
_direct_posts: tuple[DirectMessagePort, Callable[..., AbstractContextManager], Callable[..., AbstractContextManager]]
_legacy_writes = None


def bind_conversation_reads(operations: ConversationReadPort, open_scope: Callable[..., AbstractContextManager]):
    global _binding
    _binding = (operations, open_scope)


def bind_direct_messages(operations: DirectMessagePort, http_scope, hosted_scope):
    global _direct_posts
    _direct_posts = (operations, http_scope, hosted_scope)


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
