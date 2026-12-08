"""Production scheduler transaction boundaries on an isolated PostgreSQL schema."""

import sys
import threading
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

from app.business import watches as watch_rules
from app.models import (
    AgentWatch, Channel, ChannelMember, EventRecord, RoutineRecord, TimerRecord, Workspace, WorkspaceMember,
)
from app.services import poll_queries, router_model
from tests.characterization_helpers import machine, saved
from tests.postgres_helpers import worker_pg as pg  # noqa: F401
from tests.scheduler_helpers import (
    committed_messages, delivery, make_due, new_routine, new_timer, new_watch, room, route, run_due_pass,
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


@contextmanager
def observe_watch_batch_returns():
    batch = getattr(watch_rules, "expire_watch_batch", None)
    if batch is None:
        # v80's due pass called the batching entry in Boundary directly.
        from app.boundary.watches import expire_due_watches

        batch = expire_due_watches
    attempts = []
    previous = sys.getprofile()
    previous_thread = threading.getprofile()

    def profile(frame, event, result):
        if event == "return" and frame.f_code is batch.__code__ and type(result) is int:
            attempts.append(result)

    try:
        threading.setprofile(profile)
        sys.setprofile(profile)
        yield attempts
    finally:
        sys.setprofile(previous)
        threading.setprofile(previous_thread)


def test_two_scheduler_passes_claim_the_same_due_time_only_once(client, db, pg, workspace, delivery):
    """Smoke: Routines.due, Routines.claim_due, ScheduledWorkspace.stage and Routines.stamp_fire
    commit one fire across two ticks.
    """
    routine_id = due_routine(client, db, workspace)
    before = read_state(pg, workspace, routine_id=routine_id)
    both_selected_due_rows = Barrier(2, timeout=5)

    def after_select(_conn, _cursor, statement, _parameters, _context, _many):
        if "FROM routines" in statement and "routines.next_fires_at <=" in statement:
            both_selected_due_rows.wait()

    event.listen(pg, "after_cursor_execute", after_select)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            passes = [workers.submit(run_due_pass) for _ in range(2)]
            for tick in passes:
                tick.result(timeout=10)
    finally:
        event.remove(pg, "after_cursor_execute", after_select)
    fire, = committed_messages(db, workspace, "system:routine")
    assert fire.payload["routine_id"] == routine_id
    after = read_state(pg, workspace, routine_id=routine_id)
    assert before[2] < datetime.now(timezone.utc) < after[2]
    assert after[3] is not None


@pytest.mark.parametrize("last", ["cancel", "fire"])
def test_concurrent_timer_writers_use_the_status_each_loaded(client, db, pg, workspace, delivery, last):
    """Smoke: Timers.cancellation_target, Timers.due, Timers.set_status and DueTick.finish preserve
    the two writer orders.
    """
    room(db, workspace, "origin")
    timer_id = due_timer(client, db, workspace)
    middle = "fire" if last == "cancel" else "cancel"
    selected = {"cancel": Event(), "fire": Event()}
    proceed = {"cancel": Event(), "fire": Event()}
    ready_to_write, write = Event(), Event()
    connections = {}

    def after_select(conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("SELECT") and "FROM timers" in statement:
            action = "fire" if "timers.fires_at <=" in statement else "cancel"
            if not selected[action].is_set():
                connections[action] = conn
                selected[action].set()
                assert proceed[action].wait(10)

    def hold_last_write(session, *_args):
        if (session.get_bind() is pg and proceed[last].is_set() and not ready_to_write.is_set()
                and session.connection() is connections[last]):
            ready_to_write.set()
            assert write.wait(10)

    def cancel():
        response = client.delete(f"/v1/timers/{timer_id}", headers=machine(workspace))
        assert response.status_code == 200, response.text
        assert saved(response)["status"] == "cancelled"

    actions = {"cancel": cancel, "fire": run_due_pass}
    write_hook = "before_commit" if last == "cancel" else "before_flush"
    event.listen(pg, "after_cursor_execute", after_select)
    event.listen(Session, write_hook, hold_last_write)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            try:
                middle_write = workers.submit(actions[middle])
                assert selected[middle].wait(5)
                last_write = workers.submit(actions[last])
                assert selected[last].wait(5)
                actions[last]()
                proceed[last].set()
                assert ready_to_write.wait(5)
                proceed[middle].set()
                middle_write.result(timeout=5)
                assert read_state(pg, workspace, timer_id=timer_id)[0] == (
                    "fired" if middle == "fire" else "cancelled"
                )
                write.set()
                last_write.result(timeout=5)
            finally:
                for gate in (*proceed.values(), write):
                    gate.set()
    finally:
        event.remove(pg, "after_cursor_execute", after_select)
        event.remove(Session, write_hook, hold_last_write)
    assert read_state(pg, workspace, timer_id=timer_id)[0] == ("cancelled" if last == "cancel" else "fired")
    assert len(committed_messages(db, workspace, "system:timer")) == (1 if last == "cancel" else 2)


def test_losing_first_routine_claim_commits_the_carried_timer(client, db, pg, workspace, delivery):
    """Smoke: Timers.set_status, ScheduledWorkspace.stage and Routines.claim_due commit the carried
    timer even when the claim loses.
    """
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
                tick = worker.submit(run_due_pass)
                wait_for_blocked_writer(pg, pid, "UPDATE routines SET next_fires_at%", tick)
                state = read_state(pg, workspace, timer_id=timer_id, watch_id=watch_id, routine_id=routine_id)
                assert state[:2] == ("active", "active") and not state[4]
            tick.result(timeout=10)
    finally:
        event.remove(Session, "after_commit", committed)
    assert snapshots[0] == ("fired", "active", future_time, None, frozenset({"system:timer"}))
    assert snapshots[-1] == ("fired", "expired", future_time, None, frozenset({"system:timer"}))


@pytest.mark.parametrize("expiry", ["none", "quiet", "silent", "refused", "failed-flush"])
def test_timer_commits_with_watch_expiry_or_at_the_end_even_if_the_wake_rolls_back(
    client, db, pg, workspace, delivery, expiry, caplog,
):
    """Smoke: Timers.set_status, DueTick.watch_expiry, WatchWork.expiry and DueTick.finish keep
    carried timer writes across expiry.
    """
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

    def state():
        timer, watch, _, _, sources = read_state(pg, workspace, timer_id=timer_id, watch_id=watch_id)
        return timer, watch, sources

    empty = frozenset()
    only_timer = frozenset({"system:timer"})
    both = frozenset({"system:timer", "system:watch"})
    before = ("active", "active" if watch_id else None, empty)
    assert state() == before
    snapshots = [before]
    commits = []

    def observe_commit(session):
        if session.get_bind() is pg and not session.in_nested_transaction():
            snapshot = state()
            commits.append(snapshot)
            if snapshot != snapshots[-1]:
                snapshots.append(snapshot)

    event.listen(Session, "after_commit", observe_commit)
    try:
        if expiry == "failed-flush":
            with reject_write(pg, "events", "INSERT", "NEW.source = 'system:watch'"):
                with pytest.raises(PendingRollbackError):
                    run_due_pass()
        elif expiry == "refused":
            with observe_watch_batch_returns() as attempts:
                run_due_pass()
            assert attempts == [1]
        else:
            run_due_pass()
    finally:
        event.remove(Session, "after_commit", observe_commit)
    expected = {
        "none": ("fired", None, only_timer),
        "quiet": ("fired", "expired", only_timer),
        "silent": ("fired", "expired", both),
        "refused": ("fired", "active", only_timer),
        "failed-flush": ("fired", "active", only_timer),
    }[expiry]
    assert state() == expected
    assert snapshots == ([before, expected] if expected != before else [before])
    if expiry == "none":
        # Approval expiry commits its own session while the timer is pending.
        # The final due-pass commit makes the timer and its post visible.
        assert commits == [before, expected]
    elif expiry in ("refused", "failed-flush"):
        assert any(data.get("m") == ["system:timer"] for _, data in delivery.events)
        assert not any("system:watch" in (data.get("m") or []) for _, data in delivery.events)
        expected_log = ("watches: wake-up rejected: rejected by guard" if expiry == "refused"
                        else "Watch expiry failed")
        # A credential refusal attempts the expiry wake once and does not count a fire.
        assert sum(record.getMessage() == expected_log for record in caplog.records) == 1
        with Session(pg) as reader:
            assert reader.get(AgentWatch, watch_id).fires == 0


def test_failed_watch_expiry_preserves_timer_poll_head_only(client, db, pg, workspace, delivery, monkeypatch):
    """Smoke: WatchWork.rollback, ScheduledWorkspace.stage and DueTick.finish preserve only the
    carried timer's committed poll effect.
    """
    room(db, workspace, "origin")
    timer_id = due_timer(client, db, workspace)
    other = saved(client.post("/v1/workspaces", json={"name": "Watch Workspace", "agent_name": "watcher"}))
    watch_workspace = {"id": other["workspaceId"], "token": other["token"]}
    room(db, watch_workspace, "origin")
    room(db, watch_workspace, "work")
    watch_id = saved(new_watch(client, watch_workspace))["watch"]["id"]
    make_due(db, AgentWatch, watch_id, "expires_at")
    cached = {}
    monkeypatch.setattr(poll_queries.cache, "get_bytes", cached.get)
    monkeypatch.setattr(poll_queries.cache, "set_bytes", lambda key, value, _ttl: cached.update({key: value}))
    timer_head = poll_queries.poll_generation(workspace["id"])
    watch_head = poll_queries.poll_generation(watch_workspace["id"])
    with reject_write(pg, "events", "INSERT", "NEW.source = 'system:watch'"):
        with pytest.raises(PendingRollbackError):
            run_due_pass()
    assert read_state(pg, workspace, timer_id=timer_id)[0] == "fired"
    assert read_state(pg, watch_workspace, watch_id=watch_id)[1] == "active"
    assert committed_messages(db, workspace, "system:timer")
    assert not committed_messages(db, watch_workspace, "system:watch")
    assert poll_queries.poll_generation(workspace["id"]) != timer_head
    assert poll_queries.poll_generation(watch_workspace["id"]) == watch_head
    assert not delivery.invocations


def test_watch_expiry_uses_the_workspace_retained_from_timer_staging(client, db, pg, workspace, delivery):
    """Smoke: ScheduledMessages.workspace, Timers.set_status and WatchSubjects.workspace_state share
    the tick's retained Workspace.
    """
    room(db, workspace, "origin")
    room(db, workspace, "work")
    timer_id = due_timer(client, db, workspace)
    watch_id = saved(new_watch(client, workspace))["watch"]["id"]
    make_due(db, AgentWatch, watch_id, "expires_at")
    selecting_watches, proceed = Event(), Event()

    def pause_before_expiry(conn, _cursor, statement, _parameters, _context, _many):
        if "FROM agent_watches" in statement and "agent_watches.expires_at <=" in statement:
            assert conn.scalar(text("SELECT count(*) FROM events WHERE source = 'system:timer'")) == 1
            selecting_watches.set()
            assert proceed.wait(10)

    event.listen(pg, "after_cursor_execute", pause_before_expiry)
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            tick = worker.submit(run_due_pass)
            try:
                if not selecting_watches.wait(5):
                    tick.result(timeout=5)
                    pytest.fail("Due pass ended without selecting expired watches")
                visible = read_state(pg, workspace, timer_id=timer_id, watch_id=watch_id)
                assert visible[:2] == ("active", "active")
                assert not visible[4]
                with Session(pg) as writer:
                    writer.get(Workspace, workspace["id"]).status = "deleted"
                    writer.commit()
            finally:
                proceed.set()
            tick.result(timeout=5)
    finally:
        event.remove(pg, "after_cursor_execute", pause_before_expiry)
    after = read_state(pg, workspace, timer_id=timer_id, watch_id=watch_id)
    assert after[:2] == ("fired", "expired")
    assert after[4] == {"system:timer", "system:watch"}
    wake, = committed_messages(db, workspace, "system:watch")
    assert wake.metadata_["watch"]["ids"] == [watch_id]


def test_v79_due_trigger_logs_and_raises_after_a_watch_insert_fails(client, db, pg, workspace, delivery, caplog):
    """Smoke: WatchMessages.stage, WatchWork.rollback and DueTick.finish preserve the v79 failure
    boundary.

    Push 4 remaps these trigger-level observations independently of the stored state.
    """
    room(db, workspace, "origin")
    room(db, workspace, "work")
    watch_id = saved(new_watch(client, workspace))["watch"]["id"]
    make_due(db, AgentWatch, watch_id, "expires_at")
    with reject_write(pg, "events", "INSERT", "NEW.source = 'system:watch'"):
        # v79 trigger exception, independent of rollback.
        with pytest.raises(PendingRollbackError):
            run_due_pass()
    # v79 trigger log, independent of the escape and the stored outcome.
    assert any(record.getMessage() == "Watch expiry failed" for record in caplog.records)


@pytest.mark.parametrize("failure", ["before-append", "after-flush"])
def test_routine_claim_persists_and_post_faults_keep_different_last_fire_receipts(
    client, db, pg, workspace, delivery, failure,
):
    """Smoke: Routines.claim_due, ScheduledWorkspace.stage and Routines.stamp_fire distinguish claim
    commit from failed delivery.
    """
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
                    run_due_pass()
        else:
            run_due_pass()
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


def test_routine_fire_uses_the_workspace_loaded_before_the_queue_check(client, db, pg, workspace, delivery):
    """Smoke: ScheduledMessages.workspace, Routines.latest_fire and ScheduledWorkspace.stage preserve
    the loaded Workspace across a race.
    """
    routine_id = due_routine(client, db, workspace)
    checking_queue, proceed = Event(), Event()
    def pause_on_queue_check(_conn, _cursor, statement, _parameters, context, _many):
        if (not checking_queue.is_set() and statement.startswith("SELECT") and "events.source" in statement
                and "system:routine" in context.compiled_parameters[0].values()):
            checking_queue.set()
            assert proceed.wait(10)

    event.listen(pg, "after_cursor_execute", pause_on_queue_check)
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            tick = worker.submit(run_due_pass)
            try:
                if not checking_queue.wait(5):
                    tick.result(timeout=5)
                    pytest.fail("Due pass ended without reading the queue")
                with Session(pg) as writer:
                    writer.get(Workspace, workspace["id"]).status = "deleted"
                    writer.commit()
            finally:
                proceed.set()
            tick.result(timeout=5)
    finally:
        event.remove(pg, "after_cursor_execute", pause_on_queue_check)
    after = read_state(pg, workspace, routine_id=routine_id)
    assert after[2] > datetime.now(timezone.utc)
    assert after[3] is not None
    fire, = committed_messages(db, workspace, "system:routine")
    assert fire.payload["routine_id"] == routine_id


def test_routine_fire_commit_failure_rolls_back_the_post_and_stamp(client, db, pg, workspace, delivery, monkeypatch):
    """Smoke: ScheduledWorkspace.stage and Routines.stamp_fire roll back together when their
    committing transaction fails.
    """
    routine_id = due_routine(client, db, workspace)
    cached = {}
    monkeypatch.setattr(poll_queries.cache, "get_bytes", cached.get)
    monkeypatch.setattr(poll_queries.cache, "set_bytes", lambda key, value, _ttl: cached.update({key: value}))
    before_generation = poll_queries.poll_generation(workspace["id"])
    before_effects = {name: values.copy() for name, values in vars(delivery).items()}
    staged = []

    def observe_stamp(conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("UPDATE routines SET last_fired_at"):
            staged.append(conn.scalar(text("SELECT count(*) FROM events WHERE source = 'system:routine'")))

    event.listen(pg, "after_cursor_execute", observe_stamp)
    try:
        with reject_write(pg, "routines", "UPDATE", "NEW.last_fired_at IS DISTINCT FROM OLD.last_fired_at", deferred=True):
            with pytest.raises(DBAPIError, match="test rejected scheduler write"):
                run_due_pass()
    finally:
        event.remove(pg, "after_cursor_execute", observe_stamp)
    assert staged == [1]
    final = read_state(pg, workspace, routine_id=routine_id)
    assert final[2] > datetime.now(timezone.utc)
    assert final[3:] == (None, frozenset())
    assert vars(delivery) == before_effects
    assert poll_queries.poll_generation(workspace["id"]) == before_generation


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


@pytest.mark.parametrize("outcome", ["sequential", "concurrent", "rejected"])
def test_reassignment_persists_the_new_agreement_atomically(client, pg, workspace, reassignment, outcome):
    """Smoke: Routines.save and Rooms.create/add_agent persist or roll back the reassignment as one
    agreement.
    """
    routine_id, edit, context = reassignment
    with Session(pg) as reader:
        old_members = queue_members(reader, workspace, "routines:agent-alpha")
        old_next = reader.get(RoutineRecord, routine_id).next_fires_at
    assert old_members == {"agent-alpha"}

    def queue_run(request):
        started = datetime.now(timezone.utc)
        result = request.post(route(workspace, f"routines/{routine_id}/run"), headers=machine(workspace))
        finished = datetime.now(timezone.utc)
        assert saved(result) == {"status": "queued"}
        return started, finished

    if outcome == "rejected":
        with reject_write(pg, "routines", "UPDATE", "NEW.created_by = 'alternate'"):
            response = edit()
        assert response.status_code == 500 and response.text == "Internal Server Error"
    elif outcome == "concurrent":
        context.release.clear()
        run_submitted = Event()

        async def observe_request(scope, receive, send):
            if scope["type"] == "http":
                run_submitted.set()
            await client.app(scope, receive, send)

        with ThreadPoolExecutor(max_workers=2) as workers:
            patch = workers.submit(edit)
            try:
                assert context.called.wait(5)
                run = workers.submit(queue_run, TestClient(observe_request))
                assert run_submitted.wait(5)
            finally:
                context.release.set()
            assert saved(patch.result(timeout=10))["id"] == routine_id
            queued_not_before, queued_not_after = run.result(timeout=10)
    else:
        assert saved(edit())["id"] == routine_id
        queued_not_before, queued_not_after = queue_run(client)
    assert context.called.is_set()

    with Session(pg) as reader:
        row = reader.get(RoutineRecord, routine_id)
        queue = reader.scalar(select(Channel).where(Channel.workspace_id == workspace["id"],
                                                    Channel.name == "routines:alternate"))
        assert queue_members(reader, workspace, "routines:agent-alpha") == old_members
        if outcome == "rejected":
            assert queue is None
            assert (row.created_by, row.channel_name, row.message, row.context, row.next_fires_at) == (
                "agent-alpha", "routines:agent-alpha", "Inspect the queue", "Use the saved instructions.", old_next,
            )
            assert queue_members(reader, workspace, "routines:alternate") == set()
        else:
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
