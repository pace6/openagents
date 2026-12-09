"""Bind the board's task run to a request's database session."""

from fastapi import HTTPException

from app.access import verify_workspace_access
from app.boundary.issues import _STATUS, issue_access, require_issue_author, resolve_issue_viewer
from app.business.issues import IssueRejected
from app.business.task_assignment import TaskAssignmentPort, TaskCaller, TaskCard

_operation: TaskAssignmentPort


def bind_task_assignment(operation: TaskAssignmentPort, open_scope):
    global _operation, _open_scope
    _operation, _open_scope = operation, open_scope


class _IssueGate:
    """Today's issue checks of the Run action, resolved only when the task has an issue."""

    def __init__(self, db, workspace, network, token, authorization, source):
        self.db, self.workspace, self.network = db, workspace, network
        self.token, self.authorization, self.source = token, authorization, source

    def check_access(self):
        issue_access(self.network, self.db, self.token, self.authorization, write=True)

    def author(self):
        actor, _ = require_issue_author(self.db, self.authorization, self.source or "human:user")
        return actor

    def machine(self):
        return resolve_issue_viewer(self.db, self.workspace, self.token, self.authorization).machine


def assign_task(db, workspace, network, task_id, agent, source, token, authorization) -> TaskCard:
    """Run the task with the caller's credential: its own Workspace token decides the room and the kickoff."""
    caller = TaskCaller(
        source,
        bool(verify_workspace_access(workspace, token, None, db=db, min_role="member")),
        token,
        _IssueGate(db, workspace, network, token, authorization, source),
    )
    try:
        with _open_scope(db, str(workspace.id)):
            return _operation.assign_task(caller, task_id, agent)
    except IssueRejected as exc:
        raise HTTPException(_STATUS[exc.reason], str(exc)) from exc
