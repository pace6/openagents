"""PostgreSQL coverage of the issue deletion record and workflow bridge."""

import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issues import PostgresIssueBridges
from app.models import Channel, Issue, IssueThread, WorkflowRun, Workspace
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_issue_characterization import create, url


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


@pytest.mark.smoke
def test_delete_request_cancels_and_audits_in_one_transaction(client, db, pg, sign_in, caplog):
    """Issues.delete and IssueBridges.cancel_workflow share the signed delete request's commit."""
    workspace = Workspace(name="Issue delete audit")
    db.add(workspace)
    db.flush()
    workspace_id = str(workspace.id)
    issue = Issue(id="issue", number=1, workspace_id=workspace_id, title="Retire workflow",
                  created_by="human:author@issue.test")
    retired = Channel(workspace_id=workspace_id, name="issue-work-cancel", status="active")
    kept = Channel(workspace_id=workspace_id, name="kept-room", status="active")
    db.add_all([issue, retired, kept])
    db.flush()
    db.add_all([IssueThread(issue_id=issue.id, channel_id=room.id) for room in (retired, kept)])
    original = {"running": "running", "paused": "paused", "completed": "completed", "unrelated": "running"}
    for key, status in original.items():
        room = kept if key == "unrelated" else retired
        db.add(WorkflowRun(id=key, workspace_id=workspace_id, channel_name=room.name, status=status, snapshot={}))
    db.commit()
    auth = sign_in({"id": workspace_id}, "author")
    audit = (f"issue deleted ws={workspace_id} id=issue title='Retire workflow' "
             "by=author@issue.test retired=['issue-work-cancel']")
    before_commit = []

    def capture_at_commit(_connection):
        logs = [record.getMessage() for record in caplog.records if record.name == "app.routers.issues"]
        with Session(pg) as reader:
            before_commit.append((reader.get(Issue, "issue") is not None,
                                  dict(reader.execute(select(WorkflowRun.id, WorkflowRun.status)).all()), logs))

    event.listen(pg, "commit", capture_at_commit)
    try:
        with caplog.at_level(logging.INFO, logger="app.routers.issues"):
            assert saved(client.delete("/v1/issues/issue", params={"network": workspace_id}, headers=auth)) == {
                "id": "issue", "deleted": True,
            }
    finally:
        event.remove(pg, "commit", capture_at_commit)
    assert before_commit == [(True, original, [audit])]
    with Session(pg) as reader:
        assert reader.get(Issue, "issue") is None
        assert dict(reader.execute(select(WorkflowRun.id, WorkflowRun.status)).all()) == {
            **original, "running": "cancelled", "paused": "cancelled",
        }
        assert dict(reader.execute(select(Channel.name, Channel.status)).all()) == {
            "issue-work-cancel": "deleted", "kept-room": "active",
        }


def test_delete_cancels_only_live_runs_of_its_retired_room(client, db, pg, workspace, sign_in, caplog):
    author = sign_in(workspace, "author")
    issue = create(client, workspace, author, "Retire workflow")
    retired = Channel(workspace_id=workspace["id"], name="issue-work-cancel", status="active")
    kept = Channel(workspace_id=workspace["id"], name="ordinary-room", status="active")
    db.add_all([retired, kept])
    db.flush()
    db.add_all([IssueThread(issue_id=issue["id"], channel_id=room.id) for room in (retired, kept)])
    runs = [
        ("active", retired.name, "running"),
        ("waiting", retired.name, "paused"),
        ("completed", retired.name, "completed"),
        ("done", retired.name, "done"),
        ("other", kept.name, "running"),
    ]
    db.add_all(WorkflowRun(id=id_, workspace_id=workspace["id"], channel_name=room, status=status, snapshot={})
               for id_, room, status in runs)
    db.commit()

    audit_message = (
        f"issue deleted ws={workspace['id']} id={issue['id']} title='Retire workflow' "
        f"by=author@issue.test retired=['{retired.name}']"
    )
    audits_at_commit = []

    def capture_at_commit(_connection):
        audits_at_commit.append([record.getMessage() for record in caplog.records if record.name == "app.routers.issues"])

    event.listen(pg, "commit", capture_at_commit)
    try:
        with caplog.at_level(logging.INFO, logger="app.routers.issues"):
            assert saved(client.delete(url(workspace, f"/{issue['id']}"), headers=author)) == {
                "id": issue["id"], "deleted": True,
            }
    finally:
        event.remove(pg, "commit", capture_at_commit)

    assert audits_at_commit == [[audit_message]]
    assert dict(db.execute(select(WorkflowRun.id, WorkflowRun.status).where(
        WorkflowRun.workspace_id == workspace["id"],
    )).all()) == {
        "active": "cancelled", "waiting": "cancelled", "completed": "completed", "done": "done", "other": "running",
    }
    db.refresh(retired)
    db.refresh(kept)
    assert (retired.status, kept.status) == ("deleted", "active")
