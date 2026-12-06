"""Persist Workspace membership and the corresponding lifecycle events."""

from sqlalchemy import select

from app import naming
from app.access import resolve_machine_token
from app.business.agent_lifecycle import AgentConnection, ConnectedAgent
from app.infrastructure.postgres.conversations import _scope_state
from app.infrastructure.postgres.network_events import _append_event
from app.models import Channel, Node, Workspace, WorkspaceMember
from app.services import hosted_agents
from app.services.agent_sessions import validate_session
from app.services.legacy_ownership import workspace_owner_email
from app.services.virtual_rooms import presence_room


class PostgresAgentLifecycle:
    def lock_agent_namespace(self):
        store = _scope_state.get().store
        naming.lock_member_namespace(store.db, store.workspace_id)

    def find_agent(self, name):
        store = _scope_state.get().store
        return store.db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == store.workspace_id,
            WorkspaceMember.agent_name == name,
        )).scalar_one_or_none()

    def name_in_use_by(self, name):
        store = _scope_state.get().store
        return naming.find_alias_clash(store.db, store.workspace_id, name, exclude_agent=name)

    def connection_for(self, token):
        store = _scope_state.get().store
        _, node = resolve_machine_token(store.db, token)
        return AgentConnection(str(node.id), node.owner_email) if node else None

    def uses_shared_credential(self, token):
        store = _scope_state.get().store
        return bool(token and token == store.db.get(Workspace, store.workspace_id).password_hash)

    def find_legacy_connection(self, connection_id):
        store = _scope_state.get().store
        node = store.db.execute(select(Node).where(
            Node.id == connection_id,
            Node.workspace_id == store.workspace_id,
            Node.legacy_workspace_token.is_(True),
        )).scalar_one_or_none()
        return AgentConnection(str(node.id), node.owner_email) if node else None

    def allows_unowned_connection(self):
        store = _scope_state.get().store
        return store.db.get(Workspace, store.workspace_id).legacy_machine_access

    def legacy_owner(self):
        store = _scope_state.get().store
        return workspace_owner_email(store.db, store.db.get(Workspace, store.workspace_id))

    def record_activity(self, at):
        store = _scope_state.get().store
        store.db.get(Workspace, store.workspace_id).last_activity_at = at

    def save_agent(self, agent):
        store = _scope_state.get().store
        if isinstance(agent, ConnectedAgent):
            store.db.add(WorkspaceMember(workspace_id=store.workspace_id, **vars(agent)))
        store.db.flush()

    def save_agent_presence(self, agent):
        self.save_agent(agent)

    def check_session(self, name, session):
        store = _scope_state.get().store
        return validate_session(store.db, store.workspace_id, name, session)

    def resolve_busy_room(self, name, agent):
        return presence_room(_scope_state.get().store.workspace_id, name, agent)

    def release_hosted_runtime(self, agent):
        store = _scope_state.get().store
        hosted = hosted_agents.release(store.db, store.workspace_id, agent)
        return hosted.id if hosted is not None else None

    def find_master_successor(self):
        store = _scope_state.get().store
        # Preserve the legacy failure when more than one candidate is eligible.
        return store.db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == store.workspace_id,
            WorkspaceMember.status != "removed",
        ).order_by(WorkspaceMember.joined_at.asc())).scalar_one_or_none()

    def reassign_master(self, removed, successor):
        store = _scope_state.get().store
        rooms = store.db.execute(select(Channel).where(
            Channel.workspace_id == store.workspace_id,
            Channel.master_agent == removed,
        )).scalars().all()
        for room in rooms:
            room.master_agent = successor
        store.db.flush()

    def append_lifecycle_event(self, event):
        return _append_event(event)
