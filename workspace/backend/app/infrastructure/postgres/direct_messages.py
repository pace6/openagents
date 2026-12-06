"""Database inputs and approval-card staging for direct posts."""

from dataclasses import replace

from sqlalchemy import select

from app.business.conversations import Message
from app.infrastructure.postgres.conversations import _scope_state
from app.models import User, Workspace, WorkspaceMember


class PostgresDirectMessageContext:
    def session_revoked(self, message):
        from app.mods.workspace_mod import _validate_session

        if not message.source.startswith("openagents:"):
            return False
        store = _scope_state.get().store
        return _validate_session(
            store.db, store.workspace_id, message.source.removeprefix("openagents:"),
            (message.metadata or {}).get("session_id"),
        ) == "session_revoked"

    def guest_agent(self, source):
        from app.services.room_agents import is_guest_agent

        store = _scope_state.get().store
        return is_guest_agent(store.db.get(WorkspaceMember, (store.workspace_id, source.removeprefix("openagents:"))))

    def guest_person(self, source):
        from app.services.guest_links import is_guest_source

        return is_guest_source(source)

    def display_name(self, message):
        from app.services.message_identity import human_sender_email

        email = human_sender_email(message.payload, message.metadata)
        if not email:
            return ""
        db = _scope_state.get().store.db
        name = db.execute(select(User.display_name).where(User.email == email)).scalar_one_or_none()
        return (name or "").strip()

    def quiet_agent_pair(self, source, target):
        from app.services.dm_loop_guard import should_quiet

        store = _scope_state.get().store
        return should_quiet(store.db, store.workspace_id, source, target)

    async def gate(self, message, stage_card):
        from openagents.core.onm_events import Event
        from openagents.core.onm_mods import PipelineContext

        from app.services.service_requests import gate_requests

        store = _scope_state.get().store
        workspace = store.db.get(Workspace, store.workspace_id)
        context = PipelineContext(network_id=store.workspace_id, agent_address=message.source,
                                  db=store.db, workspace=workspace)
        event = Event(id=message.id, type=message.type, source=message.source, target=message.target,
                      timestamp=message.timestamp, payload=message.payload, metadata=message.metadata,
                      visibility=message.visibility, network=store.workspace_id)

        def append(card):
            stage_card(Message(card.id, store.workspace_id, card.type, card.source, card.target,
                               card.timestamp, card.payload, card.metadata, card.visibility))

        gated = await gate_requests(event, context, stage_card=append)
        return replace(message, metadata=gated.metadata)
