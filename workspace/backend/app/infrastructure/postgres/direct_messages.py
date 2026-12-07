"""Database inputs and approval-card staging for direct posts."""

from dataclasses import replace

from sqlalchemy import select

from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected

from app.access import verify_workspace_access
from app.business.approvals import HeldApprovalStaging
from app.business.conversations import Message
from app.business.notifications import NotificationStaging
from app.infrastructure.postgres.conversations import _scope_state
from app.models import User, Workspace, WorkspaceMember
from app.services.agent_sessions import validate_session
from app.services.dm_loop_guard import should_quiet
from app.services.guest_identity import is_guest_agent, is_guest_source
from app.services.message_identity import human_sender_email
from app.infrastructure.postgres.held_work import gate_direct_requests


class PostgresDirectMessageContext:
    def __init__(self, approvals: HeldApprovalStaging, notifications: NotificationStaging):
        self.approvals = approvals
        self.notifications = notifications

    def hosted_sender(self, message):
        # Only the server runtime entry can vouch for this sender. An HTTP
        # event may claim the same address or metadata without being its run.
        return _scope_state.get().runtime_sender == message.source

    def notification_effect(self, message):
        return _scope_state.get().direct_effects.notification_effect(message)

    def delivery_effect(self, posted):
        return _scope_state.get().direct_effects.delivery_effect(posted)

    def session_revoked(self, message):
        if not message.source.startswith("openagents:"):
            return False
        store = _scope_state.get().store
        return validate_session(
            store.db, store.workspace_id, message.source.removeprefix("openagents:"),
            (message.metadata or {}).get("session_id"),
        ) == "session_revoked"

    def guest_agent(self, source):
        store = _scope_state.get().store
        return is_guest_agent(store.db.get(WorkspaceMember, (store.workspace_id, source.removeprefix("openagents:"))))

    def guest_person(self, source):
        return is_guest_source(source)

    def display_name(self, message):
        email = human_sender_email(message.payload, message.metadata)
        if not email:
            return ""
        db = _scope_state.get().store.db
        name = db.execute(select(User.display_name).where(User.email == email)).scalar_one_or_none()
        return (name or "").strip()

    def quiet_agent_pair(self, source, target):
        store = _scope_state.get().store
        return should_quiet(store.db, store.workspace_id, source, target)

    async def gate(self, message, stage_card, after_commit):
        store = _scope_state.get().store
        db = store.db
        workspace = db.get(Workspace, store.workspace_id)
        event = Event(id=message.id, type=message.type, source=message.source, target=message.target,
                      timestamp=message.timestamp, payload=message.payload, metadata=message.metadata,
                      visibility=message.visibility, network=store.workspace_id)

        async def append(card):
            # The server creates this card with the workspace credential.
            # A room-scoped guest connection can never authorize a DM.
            if not verify_workspace_access(workspace, workspace.password_hash, None, db=db, min_role="member"):
                raise EventRejected("auth", "rejected by guard")
            stage_card(Message(card.id, store.workspace_id, card.type, card.source, card.target,
                               card.timestamp, card.payload, card.metadata, card.visibility))

        gated = await gate_direct_requests(event, db, workspace, append, approvals=self.approvals,
                                           notifications=self.notifications, after_commit=after_commit)
        return replace(message, metadata=gated.metadata)
