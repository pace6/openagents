"""Bot runs survive a deploy (Pixel Team #43)."""
import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select

from app.models import Channel, CloudAgentConfig, EventRecord, PendingBotRun, WorkspaceMember
from app.services import hermes_agent, run_ledger


def _bot(db, ws):
    cfg = CloudAgentConfig(id=str(uuid.uuid4()), workspace_id=ws["id"], agent_name="pixa", provider="changbot",
                           model="changbot", api_key="pbc_token", status="active")
    db.add(cfg)
    db.add(WorkspaceMember(workspace_id=ws["id"], agent_name="pixa", owner_email="boss@acme.test", status="online"))
    ch = Channel(id=str(uuid.uuid4()), workspace_id=ws["id"], name="sales", title="sales", status="active")
    db.add(ch)
    db.commit()
    return cfg


def _trigger(ws, tid="evt-1"):
    return {"id": tid, "type": "workspace.message.posted", "source": "human:boss@acme.test",
            "target": "channel/sales", "payload": {"content": "@pixa สรุปยอด"}, "metadata": {},
            "timestamp": int(time.time() * 1000)}


def _replies(db):
    db.expire_all()
    return db.execute(select(EventRecord).where(EventRecord.source == "openagents:pixa")).scalars().all()


def test_a_run_is_written_down_while_it_runs_and_gone_after(workspace, db, monkeypatch):
    cfg = _bot(db, workspace)
    seen = []

    async def fake_run(target, text, session_key, event_id, notes):
        target.on_started("run-9")
        seen.append([(r.id, r.run_id, r.agent_name) for r in db.execute(select(PendingBotRun)).scalars().all()])
        return "ยอดเดือนนี้ 1.2 ล้าน"

    monkeypatch.setattr(hermes_agent, "_run", fake_run)
    target = hermes_agent.RunTarget(root="https://gw.test/v1/agent", api_key="k")
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], _trigger(workspace), cfg, 0, target))
    (rows,) = seen
    assert rows == [("evt-1", "run-9", "pixa")]
    db.expire_all()
    assert db.execute(select(PendingBotRun)).scalars().all() == []
    assert [e.payload["content"] for e in _replies(db)] == ["ยอดเดือนนี้ 1.2 ล้าน"]


def _stale(db, ws, tid="evt-1", ago=300):
    db.add(PendingBotRun(id=tid, workspace_id=ws["id"], agent_name="pixa", run_id="run-9",
                         trigger=_trigger(ws, tid), depth=0, holder="old-host:1",
                         heartbeat_at=datetime.now(timezone.utc) - timedelta(seconds=ago)))
    db.commit()


def test_only_a_run_whose_follower_is_gone_is_claimed(workspace, db):
    _bot(db, workspace)
    _stale(db, workspace, "evt-old", ago=300)
    _stale(db, workspace, "evt-live", ago=5)
    claimed = run_ledger.claim_stale()
    assert [c[0] for c in claimed] == ["evt-old"]
    db.expire_all()
    assert db.get(PendingBotRun, "evt-old").holder == run_ledger.HOLDER
    assert run_ledger.claim_stale() == []          # just claimed: fresh again


def test_a_picked_up_run_posts_its_answer_once(workspace, db, monkeypatch):
    _bot(db, workspace)
    _stale(db, workspace)

    async def done(target, run_id, session_key):
        return "completed", "ยอดเดือนนี้ 1.2 ล้าน", None

    monkeypatch.setattr(hermes_agent, "poll_run", done)
    for claimed in run_ledger.claim_stale():
        run_ledger.resume_in_worker(claimed)
    assert [e.payload["content"] for e in _replies(db)] == ["ยอดเดือนนี้ 1.2 ล้าน"]
    assert (_replies(db)[0].metadata_ or {}).get("in_reply_to") == "evt-1"
    db.expire_all()
    assert db.execute(select(PendingBotRun)).scalars().all() == []
    # Picked up again somehow: the answer is not posted twice.
    _stale(db, workspace)
    for claimed in run_ledger.claim_stale():
        run_ledger.resume_in_worker(claimed)
    assert len(_replies(db)) == 1


def test_a_run_the_bot_no_longer_knows_says_so_instead_of_silence(workspace, db, monkeypatch):
    _bot(db, workspace)
    _stale(db, workspace)

    async def gone(target, run_id, session_key):
        return "failed", None, "Pixel Bot no longer knows this run"

    monkeypatch.setattr(hermes_agent, "poll_run", gone)
    for claimed in run_ledger.claim_stale():
        run_ledger.resume_in_worker(claimed)
    (reply,) = _replies(db)
    assert "ถูกตัดระหว่างที่เซิร์ฟเวอร์อัปเดต" in reply.payload["content"]
