"""Persist Workspace membership and the corresponding lifecycle events."""

import time
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select

from app import naming
from app.access import resolve_machine_token
from app.business.agent_lifecycle import (
    AgentConnection, AgentJoinFacts, ClaimedConnection, ConnectedAgent, ConnectionClaimState, PresenceRefusal,
    StreamSetting,
)
from app.infrastructure.postgres.conversations import _scope_state
from app.infrastructure.postgres.network_events import _append_event
from app.models import Node, Workspace, WorkspaceMember
from app.services import hosted_agents
from app.services.agent_sessions import validate_session
from app.services.legacy_ownership import workspace_owner_email
from app.services.virtual_rooms import presence_room


class PostgresAgentLifecycle:
    def agent_join_facts(self, name, token):
        store = _scope_state.get().store
        naming.lock_member_namespace(store.db, store.workspace_id)
        member = self.find_agent(name)
        now = datetime.now(timezone.utc)
        workspace = store.db.get(Workspace, store.workspace_id)
        _, node = resolve_machine_token(store.db, token)
        connection = AgentConnection(str(node.id), node.owner_email) if node else None
        return AgentJoinFacts(
            member, connection, bool(token and token == workspace.password_hash), workspace.legacy_machine_access, now,
        )

    def lookup_connection_claim(self, claimed_id):
        try:
            node_id = str(UUID(str(claimed_id)))
        except (ValueError, TypeError, AttributeError):
            return ConnectionClaimState.INVALID_ID
        store = _scope_state.get().store
        node = store.db.execute(select(Node).where(
            Node.id == node_id, Node.workspace_id == store.workspace_id,
        )).scalar_one_or_none()
        if node is None:
            return None
        return ClaimedConnection(AgentConnection(str(node.id), node.owner_email), node.legacy_workspace_token)

    def find_agent(self, name):
        store = _scope_state.get().store
        return store.db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == store.workspace_id,
            WorkspaceMember.agent_name == name,
        )).scalar_one_or_none()

    def name_claimed_by(self, name):
        store = _scope_state.get().store
        return naming.find_alias_clash(store.db, store.workspace_id, name, exclude_agent=name)

    def legacy_owner(self):
        store = _scope_state.get().store
        return workspace_owner_email(store.db, store.db.get(Workspace, store.workspace_id))

    def stream_setting(self, workspace_id):
        # Read outside the unit of work, with its own session, and cached 30 s per
        # worker: a toggle reaches new connections within 30 s; open streams
        # re-check when they reconnect (every 5-6 min).
        from app import database
        from app.services import agent_stream

        key = str(workspace_id)
        if agent_stream.allowlisted(key):
            return StreamSetting(True)
        now = time.monotonic()
        hit = agent_stream._settings_cache.get(key)
        if hit and hit[0] > now:
            return StreamSetting(False, hit[1].get("realtime_stream"))
        db = database.SessionLocal()
        try:
            settings = db.execute(select(Workspace.settings).where(Workspace.id == key)).scalar_one_or_none() or {}
        finally:
            db.close()
        agent_stream._settings_cache[key] = (now + agent_stream._SETTINGS_TTL_SECONDS, dict(settings))
        return StreamSetting(False, settings.get("realtime_stream"))

    def save_agent(self, agent, *, activity_at=None):
        store = _scope_state.get().store
        if activity_at is not None:
            store.db.get(Workspace, store.workspace_id).last_activity_at = activity_at
        if isinstance(agent, ConnectedAgent):
            store.db.add(WorkspaceMember(workspace_id=store.workspace_id, **vars(agent)))
        store.db.flush()

    def save_agent_presence(self, agent):
        self.save_agent(agent)

    def agent_for_presence(self, name, session):
        store = _scope_state.get().store
        if validate_session(store.db, store.workspace_id, name, session) == "session_revoked":
            return PresenceRefusal.REVOKED_SESSION
        return self.find_agent(name)

    def resolve_busy_room(self, name, agent):
        return presence_room(_scope_state.get().store.workspace_id, name, agent)

    def release_hosted_agent(self, agent):
        store = _scope_state.get().store
        hosted = hosted_agents.release(store.db, store.workspace_id, agent)
        return hosted.id if hosted is not None else None

    def master_candidates(self):
        store = _scope_state.get().store
        return store.db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == store.workspace_id,
            WorkspaceMember.status != "removed",
        ).order_by(WorkspaceMember.joined_at.asc())).scalars().all()

    def append_lifecycle_event(self, event):
        return _append_event(event)
