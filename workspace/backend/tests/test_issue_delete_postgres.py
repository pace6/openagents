"""PostgreSQL coverage of the issue deletion record and workflow bridge."""

import logging
from types import SimpleNamespace

from sqlalchemy import event, select

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issues import PostgresIssueBridges, PostgresIssues
from app.models import Issue, WorkflowRun, Workspace
from tests.postgres_helpers import pg  # noqa: F401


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


def test_delete_logs_the_issue_and_retired_room_before_commit(db, pg, caplog):
    """Issues.delete publishes its audit line in the issue's deletion transaction."""
    workspace = Workspace(name="Issue delete audit")
    db.add(workspace)
    db.flush()
    workspace_id = str(workspace.id)
    issue = Issue(id="issue", number=1, workspace_id=workspace_id, title="Retire workflow",
                  created_by="human:author@issue.test")
    db.add(issue)
    db.commit()
    retired = SimpleNamespace(name="issue-work-cancel")
    audit = (f"issue deleted ws={workspace_id} id=issue title='Retire workflow' "
             "by=author@issue.test retired=['issue-work-cancel']")
    audits_at_commit = []

    def capture_at_commit(_connection):
        audits_at_commit.append([record.getMessage() for record in caplog.records if record.name == "app.routers.issues"])

    event.listen(pg, "commit", capture_at_commit)
    try:
        with caplog.at_level(logging.INFO, logger="app.routers.issues"), open_read_scope(db, workspace_id):
            PostgresIssues().delete(issue, [retired], "author@issue.test")
            db.commit()
    finally:
        event.remove(pg, "commit", capture_at_commit)
    assert audits_at_commit == [[audit]]
    assert db.get(Issue, "issue") is None
