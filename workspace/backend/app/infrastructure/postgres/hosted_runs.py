"""Hosted run configurations, presence and run records (business/hosted_runs.py)."""

import asyncio
import logging
import os
import socket
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update

from app.business.hosted_runs import HostedConfig, RunRecord
from app.database import SessionLocal
from app.infrastructure.postgres.conversations import _scope_state
from app.models import CloudAgentConfig, PendingBotRun, WorkspaceMember

logger = logging.getLogger(__name__)

# A run of Pixel Bot, Hermes or Erawan OPS is followed by the server process
# that started it. A deploy stops that process, so the run is written down
# while it is followed, with a heartbeat its follower moves every HEARTBEAT
# seconds; a record whose heartbeat is older than STALE has lost its follower
# and is picked up by another server (Pixel Team #43). During a rolling deploy
# the old process keeps its heartbeat until it stops, so the new one never
# doubles a live follower.
HEARTBEAT = 20
STALE = 90
HOLDER = f"{socket.gethostname()}:{os.getpid()}"

# A hosted bot's busy rooms, at most.
_MAX_BUSY_ROOMS = 50


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _jsonable(value):
    import json
    return json.loads(json.dumps(value, default=str))


class PostgresHostedConfigs:
    def active(self, agent_names):
        store = _scope_state.get().store
        rows = store.db.execute(select(CloudAgentConfig).where(
            CloudAgentConfig.workspace_id == store.workspace_id,
            CloudAgentConfig.agent_name.in_(list(agent_names)),
            CloudAgentConfig.status == "active",
        )).scalars()
        return {row.agent_name: HostedConfig(row.agent_name, row.provider, row.model, row) for row in rows}


class PostgresHostedPresence:
    """Bots the workspace runs have no heartbeat of their own: the run marks them
    "working" in a room while it is open there (founder, 2026-11-27)."""

    def mark(self, agent, room, busy):
        workspace_id = _scope_state.get().store.workspace_id
        db = SessionLocal()
        try:
            member = db.execute(select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == str(workspace_id),
                WorkspaceMember.agent_name == agent,
            ).with_for_update()).scalar_one_or_none()
            if member is None:
                return
            rooms = [c for c in (member.busy_channels or []) if c != room]
            if busy:
                rooms.append(room)
            member.busy_channels = rooms[-_MAX_BUSY_ROOMS:]
            member.presence_state = "working" if rooms else "idle"
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("bot_presence: could not mark %s in %s", agent, room, exc_info=True)
        finally:
            db.close()

    def clear(self):
        db = SessionLocal()
        try:
            for member in db.execute(
                select(WorkspaceMember).where(WorkspaceMember.agent_type.like("cloud:%"))
            ).scalars():
                if member.busy_channels or member.presence_state == "working":
                    member.busy_channels = []
                    member.presence_state = "idle"
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("bot_presence: could not clear at startup", exc_info=True)
        finally:
            db.close()


class PostgresRunRecords:
    def __init__(self):
        # The heartbeat task of each run this process follows, by (trigger id, agent).
        self._beats: dict[tuple[str, str], asyncio.Task] = {}

    async def started(self, record):
        await asyncio.to_thread(self._write, record)
        key = (record.trigger_id, record.agent)
        previous = self._beats.pop(key, None)
        if previous is not None:
            previous.cancel()
        self._beats[key] = asyncio.create_task(self._keep_fresh(record.trigger_id))

    def finished(self, record):
        task = self._beats.pop((record.trigger_id, record.agent), None)
        if task is not None:
            task.cancel()
        db = SessionLocal()
        try:
            db.execute(delete(PendingBotRun).where(PendingBotRun.id == str(record.trigger_id)))
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()

    def claim_stale(self, limit):
        db = SessionLocal()
        try:
            rows = db.execute(
                select(PendingBotRun).where(PendingBotRun.heartbeat_at < _now() - timedelta(seconds=STALE))
                .order_by(PendingBotRun.created_at).limit(limit).with_for_update(skip_locked=True)
            ).scalars().all()
            out = []
            for row in rows:
                row.holder, row.heartbeat_at = HOLDER, _now()
                out.append(RunRecord(row.id, str(row.workspace_id), row.agent_name, row.run_id,
                                     dict(row.trigger or {}), int(row.depth or 0)))
            db.commit()
            return out
        except Exception:
            db.rollback()
            logger.warning("run_ledger: could not claim stale runs", exc_info=True)
            return []
        finally:
            db.close()

    def _write(self, record):
        db = SessionLocal()
        try:
            db.merge(PendingBotRun(
                id=str(record.trigger_id), workspace_id=str(record.workspace), agent_name=record.agent,
                run_id=str(record.run_id), trigger=_jsonable(record.trigger), depth=int(record.depth or 0),
                holder=HOLDER, heartbeat_at=_now(),
            ))
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("run_ledger: could not record run %s", record.run_id, exc_info=True)
        finally:
            db.close()

    async def _keep_fresh(self, trigger_id):
        while True:
            await asyncio.sleep(HEARTBEAT)
            await asyncio.to_thread(self._beat, trigger_id)

    def _beat(self, trigger_id):
        db = SessionLocal()
        try:
            db.execute(update(PendingBotRun).where(PendingBotRun.id == str(trigger_id),
                                                   PendingBotRun.holder == HOLDER)
                       .values(heartbeat_at=_now()))
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()
