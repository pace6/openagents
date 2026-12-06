from concurrent.futures import Future
from threading import Event

import pytest

from app import database
from app.database import SessionLocal
from app.services import cloud_agent, hosted_agents


@pytest.fixture(scope="module", autouse=True)
def unavailable_database_between_tests(integration_app):
    def check():
        with SessionLocal() as db, pytest.raises(RuntimeError, match="No test database is bound"):
            db.connection()
        with pytest.raises(RuntimeError, match="No test database is bound"):
            database.engine.connect()

    check()
    yield
    check()


@pytest.mark.parametrize("executor_name,label", [
    ("_cloud_executor", "cloud invocation"),
    ("_followup_executor", "cloud follow-up"),
])
def test_reports_unobserved_executor_failure(executor_name, label, drain_workspace_executors):
    error = ValueError("executor failed")

    def fail():
        raise error

    getattr(cloud_agent, executor_name).submit(fail)
    with pytest.raises(ExceptionGroup) as caught:
        drain_workspace_executors()
    assert caught.value.exceptions == (error,)
    assert error.__notes__ == [f"Workspace background job: {label} ({fail.__qualname__})"]


def test_returned_real_effect_submit_is_tracked(inline_conversation_effects, drain_workspace_executors):
    error = ValueError("effect failed")

    def fail():
        raise error

    inline_conversation_effects(fail)
    with pytest.raises(ExceptionGroup) as caught:
        drain_workspace_executors()
    assert caught.value.exceptions == (error,)
    assert error.__notes__ == [f"Workspace background job: conversation effect ({fail.__qualname__})"]


def test_tracks_hosted_agent_termination(drain_workspace_executors, monkeypatch):
    error = ValueError("termination failed")

    def fail(hosted_id):
        assert hosted_id == "hosted-test"
        with SessionLocal() as db:
            db.connection()
            raise error

    monkeypatch.setattr(hosted_agents, "finish_termination", fail)
    hosted_agents.schedule_termination("hosted-test")
    with pytest.raises(ExceptionGroup) as caught:
        drain_workspace_executors()
    assert caught.value.exceptions == (error,)
    assert error.__notes__ == [f"Workspace background job: hosted agent termination ({fail.__qualname__})"]


def test_reports_timeout_while_worker_holds_connection(inline_conversation_effects, drain_workspace_executors):
    checked_out, release = Event(), Event()
    error = ValueError("work failed before timeout")

    def fail():
        raise error

    def hold_connection():
        with SessionLocal() as db:
            db.connection()
            checked_out.set()
            assert release.wait(5)

    inline_conversation_effects(hold_connection)
    try:
        assert checked_out.wait(5)
        failed = cloud_agent._followup_executor.submit(fail)
        assert failed.exception(timeout=5) is error
        with pytest.raises(
            pytest.fail.Exception, match="background work exceeded 0 seconds: conversation effect",
        ) as caught:
            drain_workspace_executors(timeout=0)
        assert caught.value.__cause__.exceptions == (error,)
        assert error.__notes__ == [f"Workspace background job: cloud follow-up ({fail.__qualname__})"]
    finally:
        release.set()


def test_reports_failure_after_a_background_job_timed_out(monkeypatch):
    from tests import conftest

    future = Future()
    future.set_exception(ValueError("termination failed after timeout"))
    overdue = {future: ("hosted agent termination", "late_worker")}
    monkeypatch.setattr(conftest, "_overdue_jobs", overdue)

    with pytest.warns(pytest.PytestWarning, match="previous test") as warnings:
        conftest._wait_for_overdue_jobs()

    report = str(warnings[0].message)
    assert "ValueError: termination failed after timeout" in report
    assert "hosted agent termination (late_worker)" in report
    assert overdue == {}
