"""Clock-driven entry points for scheduled Workspace work."""

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy.exc import PendingRollbackError

from app.boundary.watches import expire_due_watches
from app.business.scheduling import RoutineSchedulePort, TimerPort


logger = logging.getLogger(__name__)
TIMER_LOOP_INTERVAL_SECONDS = 10
MAINTENANCE_EVERY_N_CYCLES = 30

_timers: TimerPort
_routines: RoutineSchedulePort


def bind_due_jobs(timers: TimerPort, routines: RoutineSchedulePort, open_scope) -> None:
    global _timers, _routines, _open_scope
    _timers, _routines, _open_scope = timers, routines, open_scope


async def run_due_pass() -> None:
    # Checking out a session and staging messages can both block the request loop.
    await asyncio.to_thread(_run_due_pass_blocking)


def _run_due_pass_blocking() -> None:
    asyncio.run(_run_due_tick())


async def _run_due_tick() -> None:
    from app.database import SessionLocal

    with SessionLocal() as db, _open_scope(db, None):
        now = datetime.now(timezone.utc)
        staged_timers = await _timers.stage_due_timers(now)
        candidates = _routines.due_routines(now)
        for candidate in candidates:
            if _routines.claim_due_routine(candidate, now):
                await _routines.fire_routine(candidate, now)

        carry_timers = bool(staged_timers and not candidates)
        expiry_failure = None
        try:
            await expire_due_watches(db, now, protect_timer_writes=carry_timers)
        except Exception as exc:
            logger.exception("Watch expiry failed")
            if carry_timers and isinstance(exc, PendingRollbackError) and db.is_active:
                expiry_failure = exc

        try:
            from app.services.approvals import expire_and_tell

            await asyncio.to_thread(expire_and_tell)
        except Exception:
            logger.exception("Approval expiry failed")

        db.commit()
        if expiry_failure is not None:
            raise expiry_failure


async def run_scheduler(maintenance, onboarding, *, sleep=asyncio.sleep) -> None:
    from app.boundary.browser_maintenance import sweep_browser_tabs

    cycle = 0
    browser_sweep_task = None
    while True:
        try:
            await run_due_pass()
            cycle += 1
            if cycle % 3 == 0:
                from app.services import run_ledger
                from app.services.cloud_agent import _cloud_executor

                for claimed in await asyncio.to_thread(run_ledger.claim_stale):
                    _cloud_executor.submit(run_ledger.resume_in_worker, claimed)
            if cycle % MAINTENANCE_EVERY_N_CYCLES == 0:
                await asyncio.to_thread(maintenance)
                await asyncio.to_thread(onboarding)
                if browser_sweep_task is None or browser_sweep_task.done():
                    browser_sweep_task = asyncio.create_task(sweep_browser_tabs())
        except Exception:
            logger.exception("Timer loop error")
        await sleep(TIMER_LOOP_INTERVAL_SECONDS)
