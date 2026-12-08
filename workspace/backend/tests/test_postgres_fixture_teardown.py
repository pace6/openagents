from threading import Event
from types import SimpleNamespace

import pytest

from app.models import Workspace
from app.services import notify, push
from tests.postgres_helpers import worker_pg as pg  # noqa: F401


@pytest.fixture
def pending_push():
    return SimpleNamespace(release=Event(), sent=[], id=None)


@pytest.fixture
def drain_workspace_executors(drain_workspace_executors, pending_push):
    def drain():
        pending_push.release.set()
        drain_workspace_executors()
        if pending_push.id is not None:
            assert pending_push.sent == [pending_push.id]

    return drain


def test_postgres_teardown_delivers_a_queued_push_before_clearing_its_row(db, monkeypatch, pending_push):
    workspace = Workspace(name="Push teardown")
    db.add(workspace)
    db.flush()
    send = notify._send

    def send_on_teardown(snapshot):
        assert pending_push.release.wait(3), "the PostgreSQL fixture never drained the queued push"
        send(snapshot)

    monkeypatch.setattr(notify, "_send", send_on_teardown)
    monkeypatch.setattr(push, "fanout_for_notification", lambda snapshot: pending_push.sent.append(snapshot["id"]))
    record = notify.notify(
        db, str(workspace.id), source="system:approval", title="Approval requested", message="Review this request",
        priority="high", reason="approval", recipient_email="reviewer@example.test",
    )
    pending_push.id = record.id
    db.commit()
    assert pending_push.sent == []
