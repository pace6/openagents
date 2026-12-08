"""Production scheduler transaction boundaries on an isolated PostgreSQL schema."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text, update
from sqlalchemy.orm import Session

from app.models import (
    Channel, ChannelMember, EventRecord, RoutineRecord, TimerRecord, WorkspaceMember,
)
from app.services import router_model
from tests.characterization_helpers import machine, saved
from tests.postgres_helpers import worker_pg as pg  # noqa: F401
from tests.scheduler_helpers import (
    delivery, make_due, new_routine, new_timer, room, route, run_due_pass,
)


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


def wait_for_blocked_writer(engine, holder, query, future):
    """Wait for PostgreSQL's actual lock dependency before releasing the holder."""
    deadline = time.monotonic() + 2.5
    sql = text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE datname = current_database() AND query LIKE :query
              AND :holder = ANY(pg_blocking_pids(pid))
        )
    """)
    with engine.connect() as reader:
        while time.monotonic() < deadline:
            if future.done():
                pytest.fail(f"Writer finished before blocking: {future.result()}")
            reader.execute(text("SELECT pg_stat_clear_snapshot()"))
            if reader.scalar(sql, {"query": query, "holder": holder}):
                return
            time.sleep(0.02)
    pytest.fail(f"PostgreSQL did not observe a writer waiting on PID {holder}")


def due_timer(client, db, workspace):
    timer = saved(new_timer(client, workspace))
    make_due(db, TimerRecord, timer["id"], "fires_at")
    return timer["id"]


def test_timer_commits_with_watch_expiry_or_at_the_end_even_if_the_wake_rolls_back(
    client, db, pg, workspace, delivery,
):
    """Smoke: when no Watch is due, the Approval and Timer commits remain distinct."""
    room(db, workspace, "origin")
    timer_id = due_timer(client, db, workspace)

    def state():
        with Session(pg) as reader:
            timer = reader.get(TimerRecord, timer_id)
            sources = reader.scalars(select(EventRecord.source).where(
                EventRecord.network_id == workspace["id"], EventRecord.source.like("system:%"),
                EventRecord.type == "workspace.message.posted",
            ))
            return timer.status, frozenset(sources)

    before = ("active", frozenset())
    assert state() == before
    commits = []

    def observe_commit(session):
        if session.get_bind() is pg and not session.in_nested_transaction():
            commits.append(state())

    event.listen(Session, "after_commit", observe_commit)
    try:
        run_due_pass()
    finally:
        event.remove(Session, "after_commit", observe_commit)

    expected = ("fired", frozenset({"system:timer"}))
    assert state() == expected
    assert commits == [before, expected]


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
    """Smoke: editing the agent keeps the agreement, and run-now uses the new queue."""
    routine_id, edit, context = reassignment
    with Session(pg) as reader:
        old_members = queue_members(reader, workspace, "routines:agent-alpha")
        old_next = reader.get(RoutineRecord, routine_id).next_fires_at
    assert old_members == {"agent-alpha"}

    assert saved(edit())["id"] == routine_id
    queued_not_before = datetime.now(timezone.utc)
    result = client.post(route(workspace, f"routines/{routine_id}/run"), headers=machine(workspace))
    queued_not_after = datetime.now(timezone.utc)
    assert saved(result) == {"status": "queued"}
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
        assert queued_not_before <= row.next_fires_at <= queued_not_after
        assert row.next_fires_at < old_next


@pytest.mark.parametrize("changes", [{"status": "active"}, {"interval_minutes": 120}], ids=["resume", "reschedule"])
def test_mixed_reassignment_keeps_the_concurrent_run_now_receipt_and_due_time(client, db, pg, workspace, reassignment, changes):
    """Smoke: Routines.save and Routines.lock_for_run preserve the original transaction and concurrent
    run receipt.
    """
    routine_id, edit, context = reassignment
    if "status" in changes:
        paused = client.patch(f"/v1/routines/{routine_id}", headers=machine(workspace), json={
            "network": workspace["id"], "status": "paused",
        })
        assert saved(paused)["status"] == "paused"
        make_due(db, RoutineRecord, routine_id, "next_fires_at")
    context.release.clear()
    holder = []
    saving_run, release_run = Event(), Event()

    def observe_lock(conn, _cursor, statement, _params, _context, _many):
        if not context.called.is_set() and statement.startswith("UPDATE routines "):
            holder.append(conn.scalar(text("SELECT pg_backend_pid()")))

    def hold_run_write(_conn, _cursor, statement, _params, _context, _many):
        assignments = statement.partition(" WHERE ")[0]
        if assignments.startswith("UPDATE routines SET next_fires_at=") and "," not in assignments:
            saving_run.set()
            assert release_run.wait(5)

    event.listen(pg, "after_cursor_execute", observe_lock)
    event.listen(pg, "before_cursor_execute", hold_run_write)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            patch_started = datetime.now(timezone.utc)
            patch = workers.submit(edit, **changes)
            try:
                assert context.called.wait(5)
                run_started = datetime.now(timezone.utc)
                run = workers.submit(client.post, route(workspace, f"routines/{routine_id}/run"),
                                     headers=machine(workspace))
                assert len(holder) == 1
                wait_for_blocked_writer(pg, holder[0], "%FROM routines%FOR UPDATE%", run)
                context.release.set()
                assert saving_run.wait(5)
                with Session(pg) as reader:
                    committed_edit = reader.get(RoutineRecord, routine_id)
                    edit_due = committed_edit.next_fires_at
                    assert (committed_edit.status, committed_edit.created_by, committed_edit.message) == (
                        "active", "alternate", "Check the report again",
                    )
                    interval = timedelta(minutes=changes.get("interval_minutes", 60))
                    assert committed_edit.schedule_interval_minutes == interval.total_seconds() / 60
                    assert patch_started + interval <= edit_due <= datetime.now(timezone.utc) + interval
                    response = saved(patch.result(timeout=10))
                    assert response["id"] == routine_id
                    assert (response["schedule_hour"], response["schedule_minute"], response["schedule_days"],
                            response["schedule_interval_minutes"], datetime.fromisoformat(response["next_fires_at"])) == (
                        committed_edit.schedule_hour, committed_edit.schedule_minute, committed_edit.schedule_days,
                        committed_edit.schedule_interval_minutes, edit_due,
                    )
            finally:
                context.release.set()
                release_run.set()
            assert saved(run.result(timeout=10)) == {"status": "queued"}
            run_finished = datetime.now(timezone.utc)
    finally:
        event.remove(pg, "after_cursor_execute", observe_lock)
        event.remove(pg, "before_cursor_execute", hold_run_write)

    with Session(pg) as reader:
        queued_due = reader.get(RoutineRecord, routine_id).next_fires_at
    assert run_started <= queued_due <= run_finished < edit_due


def test_v79_reassignment_flushes_and_blocks_run_now_while_awaiting_context(client, pg, workspace, reassignment):
    """Smoke: Routines.save, Rooms.create and Routines.lock_for_run preserve the v79 flush order while
    context awaits.

    A new queue's flush holds the PATCH's write while the provider runs.
    """
    routine_id, edit, context = reassignment
    context.release.clear()
    writes = []
    staged_routine = []

    def record_write(conn, _cursor, statement, _params, _context, _many):
        for prefix in ("INSERT INTO channels ", "INSERT INTO channel_members ", "UPDATE routines "):
            if statement.startswith(prefix):
                writes.append((conn.scalar(text("SELECT pg_backend_pid()")), prefix.strip()))
        if statement.startswith("UPDATE routines ") and not context.called.is_set():
            staged_routine.append(conn.execute(select(RoutineRecord.created_by, RoutineRecord.channel_name,
                                                      RoutineRecord.message, RoutineRecord.context)
                                               .where(RoutineRecord.id == routine_id)).one())

    event.listen(pg, "after_cursor_execute", record_write)
    try:
        with ThreadPoolExecutor(max_workers=2) as worker:
            request = worker.submit(edit)
            try:
                assert context.called.wait(5)
                assert len(writes) == 2
                writer_pid = writes[0][0]
                assert writes == [(writer_pid, "INSERT INTO channels"), (writer_pid, "UPDATE routines")]
                assert staged_routine == [
                    ("agent-alpha", "routines:agent-alpha", "Check the report again", "Use the saved instructions.")
                ]
                with Session(pg) as reader:
                    assert reader.scalar(select(Channel.id).where(Channel.name == "routines:alternate")) is None
                    row = reader.get(RoutineRecord, routine_id)
                    assert (row.created_by, row.message) == ("agent-alpha", "Inspect the queue")
                run_now = worker.submit(client.post, route(workspace, f"routines/{routine_id}/run"),
                                        headers=machine(workspace))
                wait_for_blocked_writer(pg, writer_pid, "%FROM routines%FOR UPDATE%", run_now)
            finally:
                context.release.set()
            assert saved(request.result(timeout=10))["id"] == routine_id
            assert saved(run_now.result(timeout=10)) == {"status": "queued"}
            assert [statement for pid, statement in writes if pid == writer_pid] == [
                "INSERT INTO channels", "UPDATE routines", "INSERT INTO channel_members", "UPDATE routines",
            ]
            assert [statement for pid, statement in writes if pid != writer_pid] == ["UPDATE routines"]
    finally:
        event.remove(pg, "after_cursor_execute", record_write)


def test_reassignment_creates_the_queue_before_a_competing_routine_post(client, pg, workspace, reassignment):
    """Smoke: Routines.save and Rooms.create/add_agent keep queue creation ordered across competing
    agreements.
    """
    routine_id, edit, context = reassignment
    context.release.clear()
    holder = []

    def record_insert(conn, _cursor, statement, _params, _context, _many):
        if statement.startswith("INSERT INTO channels ") and not context.called.is_set():
            holder.append(conn.scalar(text("SELECT pg_backend_pid()")))

    event.listen(pg, "after_cursor_execute", record_insert)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            patch = workers.submit(edit)
            try:
                assert context.called.wait(5)
                assert len(holder) == 1
                competing_client = TestClient(client.app, raise_server_exceptions=False)
                create = workers.submit(new_routine, competing_client, workspace, source="alternate", name="Competing")
                wait_for_blocked_writer(pg, holder[0], "INSERT INTO channels %", create)
            finally:
                context.release.set()
            assert saved(patch.result(timeout=10))["id"] == routine_id
            response = create.result(timeout=10)
            assert (response.status_code, response.text) == (500, "Internal Server Error")
    finally:
        event.remove(pg, "after_cursor_execute", record_insert)
    with Session(pg) as reader:
        row, = reader.scalars(select(RoutineRecord).where(RoutineRecord.workspace_id == workspace["id"]))
        assert (row.id, row.channel_name, row.created_by, row.message) == (
            routine_id, "routines:alternate", "alternate", "Check the report again",
        )
        assert queue_members(reader, workspace, "routines:alternate") == {"alternate"}
        assert queue_members(reader, workspace, "routines:agent-alpha") == {"agent-alpha"}
