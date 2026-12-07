"""Deletion keeps workflow cancellation in the issue's transaction."""

import logging

from sqlalchemy import event, select

from app.models import Channel, IssueThread, WorkflowRun
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_issue_characterization import create, url
from tests.test_visibility import no_push  # noqa: F401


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
