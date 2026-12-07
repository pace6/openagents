"""Use the request's session and Access's existing credential and profile rules."""

from dataclasses import replace
from types import SimpleNamespace

from app.access import approval_decision_actor, verify_workspace_access
from app.business.access import DecisionActor
from app.infrastructure.postgres.conversations import _scope_state
from app.services.room_agent_event_access import sanitize_scoped_post, scoped_event_allowed, scoped_node


class PostgresWorkspaceRequestAccess:
    def request_allowed(self, workspace, caller):
        return verify_workspace_access(workspace, caller.workspace_credential, caller.authorization)


class PostgresSharedEventAccess:
    def __init__(self, db):
        self.db = db

    def event_write_allowed(self, workspace):
        return verify_workspace_access(workspace, workspace.password_hash, None, db=self.db, min_role="member")

    def message_credential(self, workspace, message):
        credential = workspace.password_hash
        if verify_workspace_access(workspace, credential, None, db=self.db, min_role="member"):
            return message
        if credential and (node := scoped_node(self.db, workspace.id, credential)) and scoped_event_allowed(node, message):
            event = SimpleNamespace(type=message.type, payload=message.payload, metadata=message.metadata)
            sanitize_scoped_post(event)
            return replace(message, payload=event.payload, metadata=event.metadata)
        return None


class PostgresWorkspaceAccess:
    def allowed(self, workspace, caller, *, minimum_role=None):
        db = _scope_state.get().store.db
        return verify_workspace_access(workspace, caller.workspace_credential, caller.authorization, db=db,
                                       min_role=minimum_role)

    def decision_actor(self, workspace, caller):
        db = _scope_state.get().store.db
        actor, label, role = approval_decision_actor(db, workspace, caller.workspace_credential, caller.authorization)
        return DecisionActor(actor, label, role) if actor is not None else None
