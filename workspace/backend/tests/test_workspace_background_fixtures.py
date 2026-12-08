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
