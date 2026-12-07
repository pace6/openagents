"""Production scheduler transaction boundaries on an isolated PostgreSQL schema."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import DBAPIError, PendingRollbackError
from sqlalchemy.orm import Session

from app import main
from app.database import SessionLocal
from app.models import (
    AgentWatch, Channel, ChannelMember, EventRecord, RoutineRecord, TimerRecord, Workspace, WorkspaceMember,
)
from app.services import router_model, watches
from tests.test_issue_kanban_postgres import pg  # noqa: F401
from tests.test_scheduler_characterization import (
    committed_messages, delivery, machine, make_due, new_routine, new_timer, new_watch, room, route, saved,
)


@pytest.fixture(autouse=True)
def scheduler_database(pg, monkeypatch):
    # pg binds the HTTP dependency and db fixture. The actual timer entry opens
    # its own application session, so bind that factory to the same scratch schema.
    monkeypatch.setitem(SessionLocal.kw, "bind", pg)


@contextmanager
def reject_write(engine, table, when, condition):
    """A real trigger fault in the fixture's private PostgreSQL schema."""
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE FUNCTION deny_scheduler_write() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'test rejected scheduler write';
            END;
            $$
        """)
        conn.exec_driver_sql(f"""
            CREATE TRIGGER deny_scheduler_write BEFORE {when} ON {table}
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


def due_routine(client, db, workspace):
    routine = saved(new_routine(client, workspace))
    make_due(db, RoutineRecord, routine["id"], "next_fires_at")
    return routine["id"]


def read_state(engine, workspace, *, timer_id=None, watch_id=None, routine_id=None):
    with Session(engine) as reader:
        timer = reader.get(TimerRecord, timer_id) if timer_id else None
        watch = reader.get(AgentWatch, watch_id) if watch_id else None
        routine = reader.get(RoutineRecord, routine_id) if routine_id else None
        sources = reader.scalars(select(EventRecord.source).where(
            EventRecord.network_id == workspace["id"], EventRecord.source.like("system:%"),
            EventRecord.type == "workspace.message.posted",
        )).all()
        return (
            timer.status if timer else None,
            watch.status if watch else None,
            routine.next_fires_at if routine else None,
            routine.last_fired_at if routine else None,
            frozenset(sources),
        )


def test_two_scheduler_passes_claim_the_same_due_time_only_once(client, db, pg, workspace, delivery):
    routine_id = due_routine(client, db, workspace)
    before = read_state(pg, workspace, routine_id=routine_id)
    both_selected_due_rows = Barrier(2, timeout=5)

    def after_select(_conn, _cursor, statement, _parameters, _context, _many):
        if "FROM routines" in statement and "routines.next_fires_at <=" in statement:
            both_selected_due_rows.wait()

    event.listen(pg, "after_cursor_execute", after_select)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            passes = [workers.submit(asyncio.run, main._fire_due()) for _ in range(2)]
            for tick in passes:
                tick.result(timeout=10)
    finally:
        event.remove(pg, "after_cursor_execute", after_select)
    fire, = committed_messages(db, workspace, "system:routine")
    assert fire.payload["routine_id"] == routine_id
    after = read_state(pg, workspace, routine_id=routine_id)
    assert before[2] < datetime.now(timezone.utc) < after[2]
    assert after[3] is not None


def test_losing_first_routine_claim_commits_the_carried_timer(client, db, pg, workspace, delivery):
    room(db, workspace, "origin")
    timer_id = due_timer(client, db, workspace)
    routine_id = due_routine(client, db, workspace)
    watch_id = saved(new_watch(client, workspace, subject_kind="agent", subject="agent-alpha"))["watch"]["id"]
    make_due(db, AgentWatch, watch_id, "expires_at", fires=1)
    snapshots = []

    def committed(session):
        if session.get_bind() is pg and not session.in_nested_transaction():
            snapshots.append(read_state(pg, workspace, timer_id=timer_id, watch_id=watch_id, routine_id=routine_id))

    event.listen(Session, "after_commit", committed)
    future_time = datetime.now(timezone.utc) + timedelta(minutes=40)
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            with pg.begin() as winner:
                pid = winner.scalar(text("SELECT pg_backend_pid()"))
                winner.execute(update(RoutineRecord).where(RoutineRecord.id == routine_id)
                               .values(next_fires_at=future_time))
                tick = worker.submit(asyncio.run, main._fire_due())
                wait_for_blocked_writer(pg, pid, "UPDATE routines SET next_fires_at%", tick)
                state = read_state(pg, workspace, timer_id=timer_id, watch_id=watch_id, routine_id=routine_id)
                assert state[:2] == ("active", "active") and not state[4]
            tick.result(timeout=10)
    finally:
        event.remove(Session, "after_commit", committed)
    assert snapshots[0] == ("fired", "active", future_time, None, frozenset({"system:timer"}))
    assert snapshots[-1] == ("fired", "expired", future_time, None, frozenset({"system:timer"}))


@pytest.mark.parametrize("expiry", ["none", "quiet", "silent", "refused", "failed-flush"])
def test_timer_commits_with_watch_expiry_or_at_the_end_and_rolls_back_with_a_rejected_wake(
    client, db, pg, workspace, delivery, monkeypatch, caplog, expiry,
):
    room(db, workspace, "origin")
    room(db, workspace, "work")
    timer_id = due_timer(client, db, workspace)
    watch_id = None
    if expiry != "none":
        watch_workspace = workspace
        if expiry == "refused":
            other = saved(client.post("/v1/workspaces", json={"name": "Protected Watch", "agent_name": "watcher",
                                                              "creator_email": "owner@example.test"}))
            watch_workspace = {"id": other["workspaceId"], "token": other["token"]}
            room(db, watch_workspace, "origin")
            room(db, watch_workspace, "work")
        watch_id = saved(new_watch(client, watch_workspace))["watch"]["id"]
        make_due(db, AgentWatch, watch_id, "expires_at", fires=int(expiry == "quiet"))
        if expiry == "refused":
            protected = db.get(Workspace, watch_workspace["id"])
            protected.password_hash = None
            protected.require_login = True
            db.commit()

    snapshots = []
    expire = watches.expire_due

    def state():
        timer, watch, _, _, sources = read_state(pg, workspace, timer_id=timer_id, watch_id=watch_id)
        return timer, watch, sources

    async def observe_expiry(db, now):
        before = state()
        try:
            attempts = await expire(db, now)
        except PendingRollbackError:
            snapshots.append((before, None, state()))
            raise
        snapshots.append((before, attempts, state()))
        return attempts

    monkeypatch.setattr(watches, "expire_due", observe_expiry)
    if expiry == "failed-flush":
        with reject_write(pg, "events", "INSERT", "NEW.source = 'system:watch'"), pytest.raises(PendingRollbackError):
            asyncio.run(main._fire_due())
        assert "Watch expiry failed" in caplog.text
    else:
        asyncio.run(main._fire_due())
    empty = frozenset()
    only_timer = frozenset({"system:timer"})
    both = frozenset({"system:timer", "system:watch"})
    if expiry == "none":
        assert snapshots == [(("active", None, empty), 0, ("active", None, empty))]
        assert state() == ("fired", None, only_timer)
    else:
        expected = {
            "quiet": ("fired", "expired", only_timer),
            "silent": ("fired", "expired", both),
            "refused": ("active", "active", empty),
            "failed-flush": ("active", "active", empty),
        }[expiry]
        assert snapshots == [(("active", "active", empty), None if expiry == "failed-flush" else 1, expected)]
        assert state() == expected


@pytest.mark.parametrize("failure", ["before-append", "after-flush"])
def test_routine_claim_persists_and_post_faults_keep_different_last_fire_receipts(
    client, db, pg, workspace, delivery, failure,
):
    routine_id = due_routine(client, db, workspace)
    timer_id = None
    if failure == "before-append":
        room(db, workspace, "origin")
        timer_id = due_timer(client, db, workspace)
        db.get(Workspace, workspace["id"]).status = "deleted"
        db.commit()
    observed = []
    at_append = []

    def observe_boundary(conn, _cursor, statement, _parameters, context, _many):
        if statement.startswith("INSERT INTO events ") and context.compiled_parameters[0].get("source") == "system:routine":
            at_append.append(read_state(pg, workspace, routine_id=routine_id))
        if statement.startswith("UPDATE routines SET last_fired_at"):
            outside = read_state(pg, workspace, routine_id=routine_id)
            inside = conn.scalar(text("SELECT count(*) FROM events WHERE source = 'system:routine'"))
            observed.append((outside, inside))

    event.listen(pg, "before_cursor_execute", observe_boundary)
    try:
        if failure == "after-flush":
            with reject_write(pg, "routines", "UPDATE", "NEW.last_fired_at IS NOT NULL"):
                with pytest.raises(DBAPIError, match="test rejected scheduler write"):
                    asyncio.run(main._fire_due())
        else:
            asyncio.run(main._fire_due())
    finally:
        event.remove(pg, "before_cursor_execute", observe_boundary)

    (outside, inside), = observed
    assert outside[2] > datetime.now(timezone.utc)
    assert outside[3:] == (None, frozenset())
    assert inside == (1 if failure == "after-flush" else 0)
    assert at_append == ([outside] if failure == "after-flush" else [])
    final = read_state(pg, workspace, routine_id=routine_id)
    assert final[2] == outside[2]
    assert (final[3] is None) == (failure == "after-flush")
    assert not final[4]
    assert not any(data.get("m") == ["system:routine"] for _, data in delivery.events)
    if timer_id:
        assert read_state(pg, workspace, timer_id=timer_id)[0] == "fired"
        assert not any(data.get("m") == ["system:timer"] for _, data in delivery.events)


@pytest.mark.parametrize("fail_save", [False, True])
def test_reassignment_stages_the_queue_before_context_generation_and_commits_it_with_the_routine(
    client, db, pg, workspace, monkeypatch, fail_save, delivery,
):
    routine = saved(new_routine(client, workspace))
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="alternate", agent_type="claude"))
    db.commit()
    provider_called = Event()
    finish_context = Event()
    writes = []
    staged_routine = []
    writer_pid = []

    def generate(**_):
        provider_called.set()
        assert finish_context.wait(5)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="New instructions"))])

    monkeypatch.setattr(router_model, "get_router_api_key", lambda: "test-key")
    monkeypatch.setattr(router_model, "get_llm_client",
                        lambda: (SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=generate))), "openai"))

    def record_write(conn, _cursor, statement, _params, _context, _many):
        for prefix in ("INSERT INTO channels ", "INSERT INTO channel_members ", "UPDATE routines "):
            if statement.startswith(prefix):
                writes.append(prefix.strip())
        if statement.startswith("UPDATE routines "):
            staged_routine.append(conn.execute(select(RoutineRecord.created_by, RoutineRecord.channel_name,
                                                      RoutineRecord.message, RoutineRecord.context)
                                               .where(RoutineRecord.id == routine["id"])).one())
            writer_pid.append(conn.scalar(text("SELECT pg_backend_pid()")))

    def edit():
        request = TestClient(client.app, raise_server_exceptions=False)
        return request.patch(f"/v1/routines/{routine['id']}", headers=machine(workspace), json={
            "network": workspace["id"], "source": "alternate", "message": "Check the report again",
        })

    def exercise():
        with ThreadPoolExecutor(max_workers=2) as worker:
            request = worker.submit(edit)
            run_now = None
            try:
                assert provider_called.wait(5)
                assert writes == ["INSERT INTO channels", "UPDATE routines"]
                assert staged_routine == [
                    ("agent-alpha", "routines:agent-alpha", "Check the report again", "Use the saved instructions.")
                ]
                with Session(pg) as reader:
                    assert reader.scalar(select(Channel.id).where(Channel.name == "routines:alternate")) is None
                    row = reader.get(RoutineRecord, routine["id"])
                    assert (row.created_by, row.message) == ("agent-alpha", "Inspect the queue")
                if not fail_save:
                    run_now = worker.submit(client.post, route(workspace, f"routines/{routine['id']}/run"),
                                            headers=machine(workspace))
                    wait_for_blocked_writer(pg, writer_pid[0], "%FROM routines%FOR UPDATE%", run_now)
            finally:
                finish_context.set()
            result = request.result(timeout=10)
            if run_now is not None:
                assert saved(run_now.result(timeout=10)) == {"status": "queued"}
            return result

    event.listen(pg, "after_cursor_execute", record_write)
    try:
        if fail_save:
            with reject_write(pg, "routines", "UPDATE", "NEW.created_by = 'alternate'"):
                response = exercise()
        else:
            response = exercise()
    finally:
        event.remove(pg, "after_cursor_execute", record_write)
    with Session(pg) as reader:
        row = reader.get(RoutineRecord, routine["id"])
        queue = reader.scalar(select(Channel).where(Channel.name == "routines:alternate"))
        if fail_save:
            assert response.status_code == 500 and response.text == "Internal Server Error"
            assert queue is None
            assert (row.created_by, row.message, row.context) == ("agent-alpha", "Inspect the queue",
                                                                  "Use the saved instructions.")
        else:
            assert saved(response)["id"] == routine["id"]
            assert (row.created_by, row.channel_name, row.context) == ("alternate", queue.name, "New instructions")
            assert reader.get(ChannelMember, (queue.id, "alternate")) is not None
