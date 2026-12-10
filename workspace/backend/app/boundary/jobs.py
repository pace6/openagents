"""Clock-driven entry points for scheduled Workspace work."""

import asyncio
import logging
from datetime import datetime, timezone

from app.business.scheduling import DueJobPort


logger = logging.getLogger(__name__)
TIMER_LOOP_INTERVAL_SECONDS = 10
MAINTENANCE_EVERY_N_CYCLES = 30

_due_jobs: DueJobPort


def bind_due_jobs(due_jobs: DueJobPort) -> None:
    global _due_jobs
    _due_jobs = due_jobs


async def run_due_pass() -> None:
    # Checking out a session and staging messages can both block the request loop.
    await asyncio.to_thread(_run_due_pass_blocking)


def _run_due_pass_blocking() -> None:
    asyncio.run(_due_jobs.run_due_tick(lambda: datetime.now(timezone.utc)))


async def run_scheduler(maintenance, onboarding, *, sleep=asyncio.sleep) -> None:
    """The scheduler's trigger, mounted by the app's lifespan when background jobs are on. Each cycle runs
    one due pass on a worker thread with its own event loop; after a pass that succeeds it picks up stale
    hosted runs every third cycle, and runs maintenance, onboarding and the browser sweep every thirtieth.
    It logs a failed cycle and waits 10 seconds after each one.
    """
    from app.boundary.browser_maintenance import sweep_browser_tabs

    cycle = 0
    browser_sweep_task = None
    while True:
        try:
            await run_due_pass()
            cycle += 1
            if cycle % 3 == 0:
                from app.boundary import hosted_runs

                await asyncio.to_thread(hosted_runs.resume_runs)
            if cycle % MAINTENANCE_EVERY_N_CYCLES == 0:
                await asyncio.to_thread(maintenance)
                await asyncio.to_thread(onboarding)
                if browser_sweep_task is None or browser_sweep_task.done():
                    browser_sweep_task = asyncio.create_task(sweep_browser_tabs())
        except Exception:
            logger.exception("Timer loop error")
        await sleep(TIMER_LOOP_INTERVAL_SECONDS)
