"""The composition root for the conversation read slice."""

from app.business.conversations import ConversationReads
from app.infrastructure.postgres.conversations import PostgresInbox, PostgresMessages, PostgresUnitOfWork
from app.services.event_store import Agent, EventStore, Service, Viewer


def conversation_reads(session, workspace_id, *, viewer=None, as_agent=False, head=None):
    work = PostgresUnitOfWork(session)
    if viewer is None:
        authority = Service()
    else:
        authority = Agent(viewer) if as_agent or viewer.kind == "agent" else Viewer(viewer)
    store = EventStore(work.session, str(workspace_id), authority)
    return ConversationReads(work, PostgresMessages(work, store), PostgresInbox(work, store, head))
