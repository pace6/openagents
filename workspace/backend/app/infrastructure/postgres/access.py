"""Use the request's session and Access's existing credential and profile rules."""

from dataclasses import replace
from app.business.access import (
    DecisionActor, ScopedMessageCredential, SharedMessageCredential, WorkspaceAccessSnapshot, WorkspaceCollaboratorAccess,
)
from app.infrastructure.postgres.access_identity import approval_decision_actor, verify_workspace_access
from app.infrastructure.postgres.conversations import _scope_state
from app.infrastructure.postgres.access_resources import scoped_node


def workspace_access_snapshot(workspace):
    return WorkspaceAccessSnapshot(
        str(workspace.id), workspace.status, workspace.password_hash, workspace.require_login,
        workspace.legacy_machine_access, workspace.creator_email,
        tuple(WorkspaceCollaboratorAccess(entry.email, entry.role) for entry in (workspace.collaborators or ())),
    )


class PostgresWorkspaceRequestAccess:
    def request_allowed(self, workspace, caller):
        return verify_workspace_access(workspace, caller.workspace_credential, caller.authorization)


class PostgresSharedEventAccess:
    def __init__(self, db=None):
        self.db = db

    def event_write_allowed(self, workspace):
        db = self.db if self.db is not None else _scope_state.get().store.db
        return verify_workspace_access(workspace, workspace.password_hash, None, db=db, min_role="member")

    def message_credential(self, workspace):
        credential = workspace.password_hash
        if self.event_write_allowed(workspace):
            return SharedMessageCredential()
        db = self.db if self.db is not None else _scope_state.get().store.db
        if credential and (node := scoped_node(db, workspace.id, credential)):
            return ScopedMessageCredential(node.scope_agent, node.scope_channel)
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
