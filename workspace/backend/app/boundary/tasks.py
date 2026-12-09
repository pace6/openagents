"""Bind the board's task run to a request's database session."""

from fastapi import HTTPException

from app.access import verify_workspace_access
from app.boundary.issues import _STATUS
from app.business.issues import IssueRejected
from app.business.task_assignment import TaskAssignmentPort, TaskCaller, TaskCard

_operation: TaskAssignmentPort


def bind_task_assignment(operation: TaskAssignmentPort, open_scope):
    global _operation, _open_scope
    _operation, _open_scope = operation, open_scope


def assign_task(db, workspace, task_id, agent, source, token, authorization) -> TaskCard:
    """Run the task with the caller's credentials: its own Workspace token decides the room and the kickoff."""
    caller = TaskCaller(source, bool(verify_workspace_access(workspace, token, None, db=db, min_role="member")),
                        token, authorization)
    try:
        with _open_scope(db, str(workspace.id)):
            return _operation.assign_task(caller, task_id, agent)
    except IssueRejected as exc:
        raise HTTPException(_STATUS[exc.reason], str(exc)) from exc
