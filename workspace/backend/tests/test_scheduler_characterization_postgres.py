"""Production scheduler transaction boundaries on an isolated PostgreSQL schema."""

from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Channel, ChannelMember, RoutineRecord, WorkspaceMember,
)
from app.services import router_model
from tests.characterization_helpers import machine, saved
from tests.postgres_helpers import worker_pg as pg  # noqa: F401
from tests.scheduler_helpers import delivery, new_routine  # noqa: F401


@contextmanager
def reject_write(engine, table, when, condition, *, deferred=False):
    """A real trigger fault in the fixture's private PostgreSQL schema."""
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE FUNCTION deny_scheduler_write() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'test rejected scheduler write';
            END;
            $$
        """)
        timing = "CONSTRAINT TRIGGER deny_scheduler_write AFTER" if deferred else "TRIGGER deny_scheduler_write BEFORE"
        deferral = "DEFERRABLE INITIALLY DEFERRED" if deferred else ""
        conn.exec_driver_sql(f"""
            CREATE {timing} {when} ON {table} {deferral}
            FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION deny_scheduler_write()
        """)
    try:
        yield
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP TRIGGER deny_scheduler_write ON {table}")
            conn.exec_driver_sql("DROP FUNCTION deny_scheduler_write()")


@pytest.fixture
def reassignment(client, db, workspace, monkeypatch, delivery):
    routine = saved(new_routine(client, workspace))
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="alternate", agent_type="claude"))
    db.commit()
    context = SimpleNamespace(called=Event(), release=Event())
    context.release.set()

    def generate(**_):
        context.called.set()
        assert context.release.wait(5)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="New instructions"))])

    monkeypatch.setattr(router_model, "get_router_api_key", lambda: "test-key")
    monkeypatch.setattr(router_model, "get_llm_client",
                        lambda: (SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=generate))), "openai"))

    def edit(**changes):
        request = TestClient(client.app, raise_server_exceptions=False)
        return request.patch(f"/v1/routines/{routine['id']}", headers=machine(workspace), json={
            "network": workspace["id"], "source": "alternate", "message": "Check the report again",
            **changes,
        })

    return routine["id"], edit, context


def queue_members(reader, workspace, name):
    return set(reader.scalars(select(ChannelMember.agent_name).join(Channel).where(
        Channel.workspace_id == workspace["id"], Channel.name == name,
    )))


def test_reassignment_persists_the_new_agreement_atomically(client, pg, workspace, reassignment):
    """Smoke: editing the agent keeps the agreement and creates its new queue."""
    routine_id, edit, context = reassignment
    with Session(pg) as reader:
        old_members = queue_members(reader, workspace, "routines:agent-alpha")
    assert old_members == {"agent-alpha"}

    assert saved(edit())["id"] == routine_id
    assert context.called.is_set()

    with Session(pg) as reader:
        row = reader.get(RoutineRecord, routine_id)
        queue = reader.scalar(select(Channel).where(Channel.workspace_id == workspace["id"],
                                                     Channel.name == "routines:alternate"))
        assert queue_members(reader, workspace, "routines:agent-alpha") == old_members
        assert (row.created_by, row.channel_name, row.message, row.context) == (
            "alternate", "routines:alternate", "Check the report again", "New instructions",
        )
        assert queue is not None
        assert queue_members(reader, workspace, "routines:alternate") == {"alternate"}
