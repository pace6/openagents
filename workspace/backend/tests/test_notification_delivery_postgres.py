"""Notification delivery adapters with the caller's own PostgreSQL transaction."""

import pytest

from app.business.access import WorkspaceCredentials
from app.business.notifications import NotificationPush
from app.infrastructure.postgres import notifications
from app.infrastructure.postgres.access import PostgresWorkspaceAccess
from app.infrastructure.postgres.conversations import open_read_scope
from app.models import Workspace
from app.services import notify
from tests.postgres_helpers import pg  # noqa: F401


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
def test_schedule_dispatches_only_on_caller_commit(db, monkeypatch, commit):
    """NotificationDelivery.schedule defers dispatch to the outcome of the caller's transaction."""
    row = Workspace(name="Release")
    db.add(row)
    db.flush()
    push = NotificationPush(
        "notice", str(row.id), "t", "m", "normal", "", "openagents:alpha",
        "task_completed", "", "", "",
    )
    sent = []
    monkeypatch.setattr(notify, "_dispatch", sent.append)

    with open_read_scope(db, row.id):
        notifications.PostgresNotificationDelivery().schedule(push, after_commit=None)
    assert sent == []

    if commit:
        db.commit()
        assert [snapshot["title"] for snapshot in sent] == ["t"]
    else:
        db.rollback()
        assert sent == []


def test_protected_workspace_refuses_missing_and_bad_tokens(db):
    """WorkspaceAccess.allowed refuses absent and unrecognized credentials for a protected Workspace."""
    workspace = Workspace(name="Protected", password_hash="workspace-token")
    db.add(workspace)
    db.commit()

    with open_read_scope(db, workspace.id):
        access = PostgresWorkspaceAccess()
        assert not access.allowed(workspace, WorkspaceCredentials(None, None))
        assert not access.allowed(workspace, WorkspaceCredentials("wrong", None))
