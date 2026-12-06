"""The composition root for the conversation read slice."""

from concurrent.futures import ThreadPoolExecutor

from app.boundary.conversations import bind_conversation_reads, bind_direct_messages, bind_legacy_message_writes
from app.business.conversations import ConversationReads
from app.business.direct_messages import DirectMessages
from app.infrastructure.direct_message_effects import HostedDirectMessageEffects, HttpDirectMessageEffects
from app.infrastructure.postgres.conversations import (
    PostgresAssistantNotes, PostgresInbox, PostgresMessages, PostgresUnitOfWork, open_read_scope,
)
from app.infrastructure.postgres.direct_messages import PostgresDirectMessageContext


_effects = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conversation-effects")


def schedule_effects(effect):
    _effects.submit(effect)


def bind_read_ports():
    work = PostgresUnitOfWork(schedule_effects)
    messages = PostgresMessages(work)
    bind_conversation_reads(
        ConversationReads(work, messages, PostgresInbox(work), PostgresAssistantNotes(work)),
        open_read_scope,
    )
    bind_legacy_message_writes(work, messages)
    context = PostgresDirectMessageContext()
    http = HttpDirectMessageEffects()
    hosted = HostedDirectMessageEffects()
    bind_direct_messages(
        DirectMessages(work, messages, context, http, http),
        DirectMessages(work, messages, context, hosted, hosted, hosted=True),
    )
