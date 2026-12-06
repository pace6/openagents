"""The composition root for the conversation read slice."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial

from app.boundary.conversations import (
    bind_conversation_reads, bind_direct_messages, bind_legacy_message_writes, post_hosted_direct_reply,
)
from app.business.conversations import ConversationReads
from app.business.direct_messages import DirectMessages
from app.infrastructure.direct_message_effects import DirectPostEffects
from app.infrastructure.postgres.conversations import (
    PostgresAssistantNotes, PostgresInbox, PostgresMessages, PostgresUnitOfWork, open_read_scope,
)
from app.infrastructure.postgres.direct_messages import PostgresDirectMessageContext
from app.services.event_delivery import notify_hosted_reply, notify_posted_people, publish_event_snapshot


_effects = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conversation-effects")


def schedule_effects(effect):
    _effects.submit(effect)


def bind_read_ports():
    from app.services.cloud_agent import bind_direct_reply

    work = PostgresUnitOfWork(schedule_effects)
    messages = PostgresMessages(work)
    bind_conversation_reads(
        ConversationReads(work, messages, PostgresInbox(work), PostgresAssistantNotes(work)),
        open_read_scope,
    )
    bind_legacy_message_writes(work, messages)
    context = PostgresDirectMessageContext()
    http = DirectPostEffects(notify_posted_people, publish_event_snapshot)
    hosted = DirectPostEffects(notify_hosted_reply, partial(publish_event_snapshot, invalidate=False))
    bind_direct_messages(
        DirectMessages(work, messages, context, context, context),
        partial(open_read_scope, direct_effects=http),
        partial(open_read_scope, direct_effects=hosted),
    )
    bind_direct_reply(post_hosted_direct_reply)
