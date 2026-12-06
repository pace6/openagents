"""dm_pair_summaries trigger + backfill against a real PostgreSQL.

Opt in with OPENAGENTS_TEST_POSTGRES_SCRATCH_URL pointing at a scratch
database: the test creates and drops its own events / dm_pair_summaries /
dm_summary_backfills tables there. The trigger SQL is loaded from migration
101 itself, and every check compares against conversation_pairs_query, the
aggregate the DM list uses today.
"""
import importlib.util
import os
import pathlib
import random
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from time import monotonic, sleep

import pytest
from sqlalchemy import create_engine, event, text

from app.models import DmPairSummary, DmSummaryBackfill, EventRecord
from app.services import dm_pair_summary
from app.services.event_store import _conversation_pairs_query as conversation_pairs_query

URL = os.getenv("OPENAGENTS_TEST_POSTGRES_SCRATCH_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires a scratch PostgreSQL database")

WS = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
ADDRESSES = ["human:adam@acme.test", "human:mia@acme.test", "openagents:alpha", "openagents:beta",
             "openagents:gamma", "human:system", "Human:System"]
TABLES = [EventRecord.__table__, DmPairSummary.__table__, DmSummaryBackfill.__table__]
LIVE_PAIR = ("openagents:alpha", "openagents:beta")
HISTORY_PAIR = ("openagents:alpha", "openagents:gamma")
WAIT_SECONDS = 10


def _migration():
    path = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "101_dm_pair_summaries.py"
    spec = importlib.util.spec_from_file_location("m101", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def pg(monkeypatch):
    engine = create_engine(URL)
    with engine.begin() as conn:
        for table in reversed(TABLES):
            table.drop(conn, checkfirst=True)
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        for table in TABLES:
            table.create(conn)
    monkeypatch.setattr(dm_pair_summary, "_backfilled", {})
    yield engine
    with engine.begin() as conn:
        for table in reversed(TABLES):
            table.drop(conn, checkfirst=True)
        conn.execute(text("DROP FUNCTION IF EXISTS dm_pair_summary_apply()"))
    engine.dispose()


def install_trigger(engine):
    m = _migration()
    with engine.begin() as conn:
        conn.execute(text(m.FUNCTION_SQL))
        conn.execute(text(m.TRIGGER_SQL))


def insert(conn, rng, ws=WS, ts=None, **overrides):
    row = dict(id=str(uuid.uuid4()), network_id=ws, type="workspace.message.posted",
               source=rng.choice(ADDRESSES), target=rng.choice(ADDRESSES), payload={}, metadata_={},
               timestamp=ts if ts is not None else rng.randint(1, 10_000), visibility="direct")
    roll = rng.random()
    if roll < 0.1:
        row["visibility"] = "channel"
    elif roll < 0.15:
        row["type"] = "workspace.message.status"
    elif roll < 0.2:
        row["target"] = "channel/general"
    row.update(overrides)
    conn.execute(EventRecord.__table__.insert().values(**{("metadata" if k == "metadata_" else k): v for k, v in row.items()}))
    return row["id"]


def expected(conn, ws=WS):
    return {(r.agent_a, r.agent_b): [r.last_ts, r.msg_count]
            for r in conn.execute(conversation_pairs_query(ws, 1_000_000))}


def table(conn, ws=WS):
    return dm_pair_summary.read_pairs(conn, ws)


def random_ops(engine, rng, n):
    with engine.begin() as conn:
        for _ in range(n):
            roll = rng.random()
            ids = [r[0] for r in conn.execute(text("select id from events order by random() limit 1"))]
            if roll < 0.6 or not ids:
                insert(conn, rng, ws=rng.choice([WS, WS, OTHER]))
            elif roll < 0.8:
                conn.execute(text("delete from events where id = :id"), {"id": ids[0]})
            else:
                column, value = rng.choice([("target", rng.choice(ADDRESSES)), ("source", rng.choice(ADDRESSES)),
                                            ("visibility", rng.choice(["direct", "channel"])),
                                            ("timestamp", rng.randint(1, 10_000)),
                                            ("type", rng.choice(["workspace.message.posted", "x"])),
                                            ("payload", "{}")])
                conn.execute(text(f"update events set {column} = :v where id = :id"), {"v": value, "id": ids[0]})


def test_trigger_then_backfill_matches_the_aggregate_exactly(pg):
    rng = random.Random(7)
    with pg.begin() as conn:                      # history from before the migration
        for _ in range(400):
            insert(conn, rng, ws=rng.choice([WS, OTHER]))
    install_trigger(pg)
    random_ops(pg, rng, 300)                       # live traffic before the backfill
    result = dm_pair_summary.backfill_workspace(pg, WS)
    assert result["pairs"] > 0
    with pg.connect() as conn:
        assert table(conn) == expected(conn)
    random_ops(pg, rng, 400)                       # and after it
    assert dm_pair_summary.backfill_workspace(pg, WS)["skipped"] == "already backfilled"
    assert dm_pair_summary.backfill_workspace(pg, OTHER)["pairs"] > 0
    with pg.connect() as conn:
        assert table(conn) == expected(conn)
        assert table(conn, OTHER) == expected(conn, OTHER)


def insert_dm(conn, pair, timestamp):
    insert(conn, random.Random(0), ts=timestamp, source=pair[0], target=pair[1],
           type="workspace.message.posted", visibility="direct")


@pytest.fixture
def dm_history(pg):
    with pg.begin() as conn:
        insert_dm(conn, LIVE_PAIR, 100)
        insert_dm(conn, LIVE_PAIR, 200)
        insert_dm(conn, HISTORY_PAIR, 300)
    install_trigger(pg)
    with pg.begin() as conn:
        insert_dm(conn, LIVE_PAIR, 250)


def assert_exact_backfill(pg):
    totals = {LIVE_PAIR: [400, 4], HISTORY_PAIR: [300, 1]}
    with pg.connect() as conn:
        assert table(conn) == expected(conn) == totals
    assert dm_pair_summary.backfill_workspace(pg, WS)["skipped"] == "already backfilled"
    with pg.connect() as conn:
        assert table(conn) == expected(conn) == totals


def expect_blocked_on(observer, waiter, blocker):
    deadline = monotonic() + WAIT_SECONDS
    while monotonic() < deadline:
        if observer.execute(text("SELECT :blocker = ANY(pg_blocking_pids(:waiter))"),
                            {"blocker": blocker, "waiter": waiter}).scalar_one():
            return
        sleep(0.02)
    pytest.fail(f"PostgreSQL did not report process {waiter} blocked by {blocker}")


def test_messages_arriving_during_the_backfill_are_counted_once(pg, dm_history):
    snapshot_read, resume = threading.Event(), threading.Event()

    def pause_before_claim(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO dm_summary_backfills"):
            snapshot_read.set()
            assert resume.wait(WAIT_SECONDS), "live DM did not commit after the backfill snapshot"

    event.listen(pg, "before_cursor_execute", pause_before_claim)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            backfill = executor.submit(dm_pair_summary.backfill_workspace, pg, WS)
            try:
                assert snapshot_read.wait(WAIT_SECONDS), "backfill did not finish reading its snapshot"
                with pg.begin() as live:
                    insert_dm(live, LIVE_PAIR, 400)
            finally:
                resume.set()
            assert backfill.result(timeout=WAIT_SECONDS)["pairs"] == 2
    finally:
        event.remove(pg, "before_cursor_execute", pause_before_claim)
    assert_exact_backfill(pg)


def test_backfill_preserves_the_insert_whose_summary_key_it_waits_for(pg, dm_history):
    backfill_pid = Queue(maxsize=1)

    def identify_backfill(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO dm_summary_backfills"):
            conn.exec_driver_sql("SET LOCAL statement_timeout = '20s'")
            backfill_pid.put_nowait(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())

    event.listen(pg, "before_cursor_execute", identify_backfill)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with pg.begin() as live, pg.connect() as observer:
                writer_pid = live.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
                insert_dm(live, LIVE_PAIR, 400)
                backfill = executor.submit(dm_pair_summary.backfill_workspace, pg, WS)
                expect_blocked_on(observer, backfill_pid.get(timeout=WAIT_SECONDS), writer_pid)
            assert backfill.result(timeout=WAIT_SECONDS)["pairs"] == 2
    finally:
        event.remove(pg, "before_cursor_execute", identify_backfill)
    assert_exact_backfill(pg)


def test_backfill_keeps_a_live_insert_that_waits_on_its_summary_key(pg, dm_history):
    backfill_pid, writer_pid = Queue(maxsize=1), Queue(maxsize=1)
    release_backfill = threading.Event()

    def pause_after_upsert(conn, cursor, statement, parameters, context, executemany):
        if not statement.startswith("INSERT INTO dm_pair_summaries"):
            return
        keys = context.compiled_parameters[0]
        if (keys["agent_a"], keys["agent_b"]) == LIVE_PAIR:
            backfill_pid.put_nowait(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            assert release_backfill.wait(WAIT_SECONDS * 2), "test did not release the backfill"

    def post_live_dm():
        with pg.begin() as live:
            live.exec_driver_sql("SET LOCAL statement_timeout = '20s'")
            writer_pid.put_nowait(live.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            insert_dm(live, LIVE_PAIR, 400)

    event.listen(pg, "after_cursor_execute", pause_after_upsert)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            backfill = executor.submit(dm_pair_summary.backfill_workspace, pg, WS)
            try:
                pid = backfill_pid.get(timeout=WAIT_SECONDS)
                post = executor.submit(post_live_dm)
                with pg.connect() as observer:
                    expect_blocked_on(observer, writer_pid.get(timeout=WAIT_SECONDS), pid)
            finally:
                release_backfill.set()
            assert backfill.result(timeout=WAIT_SECONDS)["pairs"] == 2
            post.result(timeout=WAIT_SECONDS)
    finally:
        event.remove(pg, "after_cursor_execute", pause_after_upsert)
    assert_exact_backfill(pg)


def test_deleting_the_newest_message_moves_last_ts_back(pg):
    install_trigger(pg)
    with pg.begin() as conn:
        rng = random.Random(1)
        insert(conn, rng, source="openagents:alpha", target="openagents:beta", ts=100, visibility="direct",
               type="workspace.message.posted")
        newest = insert(conn, rng, source="openagents:beta", target="openagents:alpha", ts=200,
                        visibility="direct", type="workspace.message.posted")
    dm_pair_summary.backfill_workspace(pg, WS)
    with pg.begin() as conn:
        assert table(conn) == {("openagents:alpha", "openagents:beta"): [200, 2]}
        conn.execute(text("delete from events where id = :id"), {"id": newest})
        assert table(conn) == {("openagents:alpha", "openagents:beta"): [100, 1]}
        conn.execute(text("delete from events where network_id = :ws"), {"ws": WS})
        assert table(conn) == {}
