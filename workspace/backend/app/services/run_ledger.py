# -*- coding: utf-8 -*-
"""
Bot runs survive a deploy (Pixel Team #43).

A run of Pixel Bot, Hermes or Erawan OPS (services/hermes_agent.py) is
followed by the server process that started it, for as long as the bot
works. A deploy stops that process, and the answer the bot was writing was
never posted: the room just went quiet. Erawan swaps servers without
dropping requests, so this was the one thing a deploy still lost.

So a run is written down while it is followed: its trigger, the run id, and
a heartbeat the follower moves every HEARTBEAT seconds. The timer loop
(`app.boundary.jobs.run_scheduler`) claims runs whose heartbeat has gone stale (their
follower is gone), polls each to its end on the bot's side, and posts the
answer as the first follower would have, once. A run the bot's side no
longer knows, or one past the run timeout, gets a short line in the room
instead of silence. During a rolling deploy the old process keeps its
heartbeat until it stops, so the new one never doubles a live follower.
"""

import asyncio
import logging
import os
import socket
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, select, update

logger = logging.getLogger(__name__)

HEARTBEAT = 20          # seconds between a follower's heartbeats
STALE = 90              # a heartbeat this old means the follower is gone
CLAIM_AT_ONCE = 10

HOLDER = f"{socket.gethostname()}:{os.getpid()}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _session():
    from app.database import SessionLocal
    return SessionLocal()


def started(workspace_id: str, agent_name: str, event_data: dict, run_id: str, depth: int) -> None:
    """The run is under way: write it down (its own session; never fails the run)."""
    from app.models import PendingBotRun
    if not event_data.get("id") or not run_id:
        return
    db = _session()
    try:
        db.merge(PendingBotRun(
            id=str(event_data["id"]), workspace_id=str(workspace_id), agent_name=agent_name,
            run_id=str(run_id), trigger=_jsonable(event_data), depth=int(depth or 0),
            holder=HOLDER, heartbeat_at=_now(),
        ))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("run_ledger: could not record run %s", run_id, exc_info=True)
    finally:
        db.close()


def beat(trigger_id: str) -> None:
    from app.models import PendingBotRun
    db = _session()
    try:
        db.execute(update(PendingBotRun).where(PendingBotRun.id == str(trigger_id), PendingBotRun.holder == HOLDER)
                   .values(heartbeat_at=_now()))
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def finished(trigger_id: Optional[str]) -> None:
    """The run ended here (answered, failed or refused): nothing to pick up."""
    from app.models import PendingBotRun
    if not trigger_id:
        return
    db = _session()
    try:
        db.execute(delete(PendingBotRun).where(PendingBotRun.id == str(trigger_id)))
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


async def heartbeat_while(trigger_id: Optional[str], awaitable):
    """Await `awaitable`, moving the run's heartbeat meanwhile."""
    if not trigger_id:
        return await awaitable

    async def pump():
        while True:
            await asyncio.sleep(HEARTBEAT)
            await asyncio.to_thread(beat, trigger_id)

    task = asyncio.create_task(pump())
    try:
        return await awaitable
    finally:
        task.cancel()


def claim_stale() -> list:
    """Runs whose follower is gone, now this process's: [(id, workspace, agent, run_id, trigger, depth)]."""
    from app.models import PendingBotRun
    db = _session()
    try:
        rows = db.execute(
            select(PendingBotRun).where(PendingBotRun.heartbeat_at < _now() - timedelta(seconds=STALE))
            .order_by(PendingBotRun.created_at).limit(CLAIM_AT_ONCE).with_for_update(skip_locked=True)
        ).scalars().all()
        out = []
        for row in rows:
            row.holder, row.heartbeat_at = HOLDER, _now()
            out.append((row.id, str(row.workspace_id), row.agent_name, row.run_id, dict(row.trigger or {}),
                        int(row.depth or 0)))
        db.commit()
        return out
    except Exception:
        db.rollback()
        logger.warning("run_ledger: could not claim stale runs", exc_info=True)
        return []
    finally:
        db.close()


def resume_in_worker(claimed: tuple) -> None:
    """Executor entry: follow one claimed run to its end and post it."""
    try:
        asyncio.run(resume(*claimed))
    except Exception:
        logger.exception("run_ledger: resuming %s failed", claimed[0])
        finished(claimed[0])


async def resume(trigger_id: str, workspace_id: str, agent_name: str, run_id: str, trigger: dict, depth: int) -> None:
    from app.models import CloudAgentConfig
    from app.services import hermes_agent
    db = _session()
    try:
        cfg = db.execute(select(CloudAgentConfig).where(
            CloudAgentConfig.workspace_id == workspace_id, CloudAgentConfig.agent_name == agent_name,
            CloudAgentConfig.status == "active")).scalar_one_or_none()
        target = hermes_agent.target_for(cfg) if cfg else None
        if target is None:
            finished(trigger_id)
            return
        logger.info("run_ledger: picking up %s's run %s on %s", agent_name, run_id, trigger_id)
        session_key = f"openagents:{workspace_id}:{trigger.get('target', '')}"
        outcome = await heartbeat_while(trigger_id, hermes_agent.poll_run(target, run_id, session_key))
        status, output, error = outcome
        if status == "completed":
            await hermes_agent.deliver_answer(db, workspace_id, trigger, cfg, depth, target, output or "", [],
                                               picked_up=True)
        else:
            from app.services.bot_reactions import reaction_of
            from app.services.virtual_rooms import is_virtual_target
            if is_virtual_target(trigger.get("target")) or (
                not reaction_of(trigger) and not hermes_agent.answered_already(db, workspace_id, agent_name, trigger)
            ):
                await hermes_agent.post_interrupted(db, workspace_id, trigger, cfg, depth, target)
    finally:
        db.close()
        finished(trigger_id)


def _jsonable(value):
    import json
    return json.loads(json.dumps(value, default=str))
