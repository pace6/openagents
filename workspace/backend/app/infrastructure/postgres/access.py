"""Use the request's session and Access's existing credential and profile rules."""

from app.access import approval_decision_actor, verify_workspace_access
from app.business.access import DecisionActor
from app.infrastructure.postgres.conversations import _scope_state


class PostgresWorkspaceAccess:
    def allowed(self, workspace, caller, *, minimum_role=None):
        db = _scope_state.get().store.db
        return verify_workspace_access(workspace, caller.workspace_credential, caller.authorization, db=db,
                                       min_role=minimum_role)

    def decision_actor(self, workspace, caller):
        db = _scope_state.get().store.db
        actor, label, role = approval_decision_actor(db, workspace, caller.workspace_credential, caller.authorization)
        return DecisionActor(actor, label, role) if actor is not None else None
