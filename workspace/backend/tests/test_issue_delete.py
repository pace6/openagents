"""Coverage of the issue deletion workflow bridge."""

from types import SimpleNamespace

from sqlalchemy import select

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issues import PostgresIssueBridges
from app.models import WorkflowRun, Workspace


def test_cancel_workflow_updates_only_live_runs_of_the_retired_room(db):
    """IssueBridges.cancel_workflow cancels running and paused runs in the named room."""
    workspace = Workspace(name="Issue work")
    other = Workspace(name="Other workflow")
    db.add_all([workspace, other])
    db.flush()
    retired = SimpleNamespace(name="issue-work-cancel")
    runs = [
        ("active", retired.name, "running", workspace),
        ("waiting", retired.name, "paused", workspace),
        ("completed", retired.name, "completed", workspace),
        ("done", retired.name, "done", workspace),
        ("another-room", "ordinary", "running", workspace),
        ("another-workspace", retired.name, "running", other),
    ]
    db.add_all(WorkflowRun(id=key, workspace_id=row.id, channel_name=room, status=status, snapshot={})
               for key, room, status, row in runs)
    db.commit()
    with open_read_scope(db, workspace.id):
        PostgresIssueBridges().cancel_workflow(retired)
    db.commit()
    assert dict(db.execute(select(WorkflowRun.id, WorkflowRun.status)).all()) == {
        "active": "cancelled", "waiting": "cancelled", "completed": "completed", "done": "done",
        "another-room": "running", "another-workspace": "running",
    }
