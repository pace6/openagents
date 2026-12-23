"""Adapter contracts of hosted runs (business/hosted_runs.py, business/driven_ports.py): presence, run records, the Hermes runner."""

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.business.hosted_run import HostedConfig, RunRecord
from app.database import SessionLocal
from app.infrastructure.agent_runtimes import bot_call
from app.infrastructure.agent_runtimes.bot_call import AnswerTimedOut
from app.infrastructure.agent_runtimes.hosted_runners import CloudRunners
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.hosted_runs import HOLDER, PostgresHostedPresence, PostgresRunRecords
from app.models import Channel, CloudAgentConfig, EventRecord, PendingBotRun, WorkspaceMember
from app.services import hermes_agent


def _bot(db, ws):
    cfg = CloudAgentConfig(id=str(uuid.uuid4()), workspace_id=ws["id"], agent_name="pixa", provider="changbot",
                           model="changbot", api_key="pbc_token", status="active")
    db.add(cfg)
    db.add(WorkspaceMember(workspace_id=ws["id"], agent_name="pixa", owner_email="boss@acme.test", status="online",
                           agent_type="cloud:changbot"))
    db.add(Channel(id=str(uuid.uuid4()), workspace_id=ws["id"], name="sales", title="sales", status="active"))
    db.commit()
    return cfg


def _trigger(tid="evt-1"):
    return {"id": tid, "type": "workspace.message.posted", "source": "human:boss@acme.test",
            "target": "channel/sales", "payload": {"content": "@pixa สรุปยอด"}, "metadata": {},
            "timestamp": int(time.time() * 1000)}


def _stale(db, ws, tid, ago, created_ago=0):
    now = datetime.now(timezone.utc)
    db.add(PendingBotRun(id=tid, workspace_id=ws["id"], agent_name="pixa", run_id="run-9", trigger=_trigger(tid),
                         depth=0, holder="old-host:1", heartbeat_at=now - timedelta(seconds=ago),
                         created_at=now - timedelta(seconds=created_ago)))
    db.commit()


def _replies(db):
    db.expire_all()
    return db.execute(select(EventRecord).where(EventRecord.source == "openagents:pixa")).scalars().all()


@pytest.mark.postgres  # the adapter's own session sets PostgreSQL transaction timeouts
def test_busy_rooms_keep_the_bot_working_until_the_last_ends(workspace, db):
    """HostedPresence.mark: a busy room joins the bot's busy rooms, an idle one leaves; working while any is busy."""
    _bot(db, workspace)
    presence = PostgresHostedPresence()

    def state():
        db.expire_all()
        member = db.get(WorkspaceMember, (workspace["id"], "pixa"))
        return member.presence_state, list(member.busy_channels or [])

    with open_read_scope(db, workspace["id"]):
        presence.mark("pixa", "a", True)
        presence.mark("pixa", "b", True)
        presence.mark("pixa", "a", False)
        assert state() == ("working", ["b"])
        presence.mark("pixa", "b", False)
    assert state() == ("idle", [])


@pytest.mark.postgres  # claiming skips records another worker holds with FOR UPDATE SKIP LOCKED
def test_stale_records_are_claimed_oldest_first_skipping_held_ones(workspace, db):
    """RunRecords.claim_stale: stale records only, oldest first, at most `limit`, never one another worker holds."""
    _bot(db, workspace)
    _stale(db, workspace, "evt-old", ago=300, created_ago=300)
    _stale(db, workspace, "evt-held", ago=300, created_ago=200)
    _stale(db, workspace, "evt-new", ago=300, created_ago=100)
    _stale(db, workspace, "evt-live", ago=5, created_ago=400)
    records = PostgresRunRecords()
    other = SessionLocal()
    try:
        other.execute(select(PendingBotRun).where(PendingBotRun.id == "evt-held").with_for_update()).scalar_one()
        assert [r.trigger_id for r in records.claim_stale(1)] == ["evt-old"]
        (claimed,) = records.claim_stale(10)
        assert (claimed.trigger_id, claimed.agent, claimed.run_id, claimed.trigger["id"]) == (
            "evt-new", "pixa", "run-9", "evt-new")
    finally:
        other.rollback()
        other.close()
    db.expire_all()
    assert db.get(PendingBotRun, "evt-old").holder == HOLDER
    assert [r.trigger_id for r in records.claim_stale(10)] == ["evt-held"]  # the others are fresh again


@pytest.mark.parametrize("outcome, said", [
    (("completed", "ยอดเดือนนี้ 1.2 ล้าน", None), "ยอดเดือนนี้ 1.2 ล้าน"),
    (("failed", None, "Pixel Bot no longer knows this run"), "ถูกตัดระหว่างที่เซิร์ฟเวอร์อัปเดต"),
], ids=["completed", "unknown-run"])
def test_a_picked_up_run_posts_its_answer_or_the_interrupted_line_once(workspace, db, monkeypatch, outcome, said):
    """HostedRunners.poll: a completed run posts its answer, one the far side no longer knows the
    interrupted line; picked up again, nothing more is posted."""
    cfg = _bot(db, workspace)

    async def poll_run(target, run_id, session_key):
        return outcome

    monkeypatch.setattr(hermes_agent, "poll_run", poll_run)
    record = RunRecord("evt-1", workspace["id"], "pixa", "run-9", _trigger(), 0)
    config = HostedConfig("pixa", "changbot", "changbot", cfg)
    for _ in range(2):
        with open_read_scope(db, workspace["id"]):
            asyncio.run(CloudRunners().poll(config, record))
    (reply,) = _replies(db)
    assert said in reply.payload["content"]
    assert (reply.metadata_ or {}).get("in_reply_to") == "evt-1"


@pytest.mark.parametrize("problem, tries, error, said", [
    (503, 4, RuntimeError, r"Hermes refused the run \(HTTP 503\)"),
    (429, 1, RuntimeError, r"Hermes refused the run \(HTTP 429\)"),
    (500, 1, RuntimeError, r"Hermes refused the run \(HTTP 500\)"),
    (httpx.ConnectTimeout(""), 4, RuntimeError, r"could not reach Hermes \(ConnectTimeout\)"),
    (httpx.ReadError(""), 1, RuntimeError, r"could not reach Hermes \(ReadError\)"),
    (httpx.ReadTimeout(""), 1, AnswerTimedOut, None),
], ids=["503", "429", "500", "no-connection", "cut-off", "not-confirmed"])
def test_a_run_start_is_sent_again_only_when_the_far_side_cannot_have_taken_it(monkeypatch, problem, tries, error,
                                                                              said):
    """The start shared by Hermes, Pixel Bot and Erawan OPS, with one Idempotency-Key for every try."""
    keys = []

    def receive(request):
        keys.append(request.headers["Idempotency-Key"])
        if isinstance(problem, Exception):
            raise problem
        return httpx.Response(problem)

    make_client = httpx.AsyncClient
    monkeypatch.setattr(hermes_agent.httpx, "AsyncClient",
                        lambda **kwargs: make_client(transport=httpx.MockTransport(receive), **kwargs))
    monkeypatch.setattr(bot_call, "compute_wait", lambda retry, rule: 0)
    target = hermes_agent.RunTarget(root="https://gw.test/v1", api_key="k")
    with pytest.raises(error, match=said):
        asyncio.run(hermes_agent._run(target, "hi", "sk", "evt-9", []))
    assert keys == ["openagents-evt-9"] * tries


def test_a_run_starts_once_per_trigger_and_says_when_the_far_side_took_it(monkeypatch):
    """The Hermes runner starts a run with Idempotency-Key openagents-<trigger id> and awaits on_started with its id."""
    starts, started = [], []

    class Response:
        status_code = 202

        def json(self):
            return {"run_id": "r1"}

        def raise_for_status(self):
            pass

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            starts.append((url, headers.get("Idempotency-Key")))
            return Response()

    async def follow(*a, **k):
        return "completed", "ok", None

    async def on_started(run_id):
        started.append(run_id)

    monkeypatch.setattr(hermes_agent.httpx, "AsyncClient", Client)
    monkeypatch.setattr(hermes_agent, "_follow_stream", follow)
    target = hermes_agent.RunTarget(root="https://gw.test/v1", api_key="k", on_started=on_started)
    assert asyncio.run(hermes_agent._run(target, "hi", "sk", "evt-9", [])) == "ok"
    assert starts == [("https://gw.test/v1/runs", "openagents-evt-9")]
    assert started == ["r1"]
