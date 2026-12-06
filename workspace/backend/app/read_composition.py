"""The composition root for the conversation read slice."""

from concurrent.futures import ThreadPoolExecutor

from app.boundary.conversations import bind_conversation_reads
from app.business.conversations import ConversationReads
from app.infrastructure.postgres.conversations import (
    PostgresAssistantNotes, PostgresInbox, PostgresMessages, PostgresUnitOfWork, open_read_scope,
)


_effects = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conversation-effects")


def schedule_effects(effect):
    _effects.submit(effect)


def bind_read_ports():
    work = PostgresUnitOfWork(schedule_effects)
    bind_conversation_reads(
        ConversationReads(work, PostgresMessages(work), PostgresInbox(work), PostgresAssistantNotes(work)),
        open_read_scope,
    )
