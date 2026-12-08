import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from app.models import Workspace
from app.services import notify, push
from tests.postgres_helpers import worker_pg as pg  # noqa: F401


pytest_plugins = ("pytester",)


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


def test_finished_worker_failure_is_reported_and_the_next_case_sees_no_row(pytester, monkeypatch):
    """Run a failing teardown and the next case in a single isolated schema."""
    backend = str(Path(__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", backend, prepend=os.pathsep)
    pytester.makepyfile("""
        from sqlalchemy import select

        from app.database import SessionLocal
        from app.models import Workspace
        from tests.postgres_helpers import worker_pg as pg

        def test_worker_fails_after_commit(inline_conversation_effects):
            def write_then_fail():
                with SessionLocal() as session:
                    session.add(Workspace(name="Committed before failure"))
                    session.commit()
                raise RuntimeError("worker failure after committing a row")

            inline_conversation_effects(write_then_fail)

        def test_next_fixture_has_no_row(db):
            assert db.scalars(select(Workspace)).all() == []
    """)
    result = pytester.runpytest_subprocess("-p", "tests.conftest", "--tb=short", "-q", timeout=35)
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines([
        "*ERROR at teardown of test_worker_fails_after_commit*",
        "*RuntimeError: worker failure after committing a row*",
    ])
