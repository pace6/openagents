"""Drive the lifespan job cadence without real clock waits or workers."""

import asyncio
from types import SimpleNamespace

import pytest

from app.boundary import browser_maintenance, jobs
from app.services import cloud_agent, run_ledger


class EndClock(Exception):
    pass


@pytest.mark.asyncio
async def test_scheduler_orders_subjobs_by_successful_cycles_and_does_not_overlap_browser_sweeps(monkeypatch):
    calls = []
    ticks = 0
    browser_started = asyncio.Event()
    finish_browser = asyncio.Event()
    browser_finished = asyncio.Event()

    async def due():
        nonlocal ticks
        ticks += 1
        calls.append((ticks, "tick"))
        if ticks == 2:
            raise RuntimeError("failed tick must not advance the cadence")

    def claim():
        calls.append((ticks, "reclaim"))
        return [f"run-{ticks}"]

    def submit(function, claimed):
        assert function is run_ledger.resume_in_worker
        assert claimed == f"run-{ticks}"
        calls.append((ticks, "resume"))

    async def browser():
        calls.append((ticks, "browser"))
        browser_started.set()
        await finish_browser.wait()
        browser_finished.set()

    async def sleep(delay):
        calls.append((ticks, f"sleep {delay}"))
        if ticks == 31:
            await asyncio.wait_for(browser_started.wait(), timeout=2)
        if ticks == 61:
            await asyncio.sleep(0)
            finish_browser.set()
            await asyncio.wait_for(browser_finished.wait(), timeout=2)
            raise EndClock

    monkeypatch.setattr(jobs, "run_due_pass", due)
    monkeypatch.setattr(run_ledger, "claim_stale", claim)
    monkeypatch.setattr(cloud_agent, "_cloud_executor", SimpleNamespace(submit=submit))
    monkeypatch.setattr(browser_maintenance, "sweep_browser_tabs", browser)
    with pytest.raises(EndClock):
        await jobs.run_scheduler(lambda: calls.append((ticks, "maintenance")),
                                 lambda: calls.append((ticks, "onboarding")), sleep=sleep)

    assert [value for tick, value in calls if tick == 2] == ["tick", "sleep 10"]
    assert [tick for tick, value in calls if value == "reclaim"] == list(range(4, 62, 3))
    assert [tick for tick, value in calls if value == "sleep 10"] == list(range(1, 62))
    assert [value for tick, value in calls if tick == 31] == [
        "tick", "reclaim", "resume", "maintenance", "onboarding", "sleep 10", "browser",
    ]
    assert [value for tick, value in calls if tick == 61] == [
        "tick", "reclaim", "resume", "maintenance", "onboarding", "sleep 10",
    ]
