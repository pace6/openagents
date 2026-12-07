"""Back off a routine whose agent keeps failing.

A routine fires on its schedule whatever the last run did. When the agent
cannot work at all — usage limit hit, CLI broken, signed out — every fire
comes back as the same error: a 10-minute routine posted ~150 identical
"usage limit" errors a day into its channel, and kept spending whatever quota
was left on retries that could not succeed.

After ``BACKOFF_AFTER`` failed runs in a row the scheduler now waits longer
before firing into that channel again (30 min, doubling, capped at 6 h), and
the first run that succeeds puts it straight back on schedule. The routine is
never paused: a usage limit resets by itself, and the routine should resume
without anyone noticing it had stopped.

Runs are judged per routine channel, which is per agent — when the agent is
what fails, every routine it owns fails alike.
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from app.business.routines import ROUTINE_STUCK_MS as ROUTINE_STUCK_MS, RoutineReply, run_outcome
from app.services.event_store import (
    EventMatch,
    EventStore,
    ExactTarget,
    Latest,
    Order,
    POSTED,
    Projection,
    Service,
    Since,
)

BACKOFF_AFTER = 2
BACKOFF_BASE_MS = 30 * 60 * 1000
BACKOFF_MAX_MS = 6 * 60 * 60 * 1000
# Enough history to reach the cap: 2 failures → 30 min, … 6 → 6 h.
LOOKBACK_FIRES = 8

def consecutive_failed_runs(
    db: Session, workspace_id: str, channel_name: str, agent_name: str,
) -> tuple[int, Optional[int]]:
    """Failed runs in a row, newest first, and the latest fire's timestamp (ms).

    Counting stops at the first run that succeeded or has not answered yet —
    an unanswered run may still be working, and is not a failure.
    """
    target = f"channel/{channel_name}"
    store = EventStore(db, workspace_id, Service())
    room = ExactTarget(target)
    fires = store.read_events(
        room, Latest(LOOKBACK_FIRES, Order.NEWEST_BY_TIME), EventMatch(type=POSTED, source="system:routine"), Projection.TIMESTAMP,
    )
    if not fires:
        return 0, None

    replies = store.read_messages(
        room, Since(fires[-1], order=Order.OLDEST_BY_TIME, inclusive=False), EventMatch(source=f"openagents:{agent_name}"),
    )

    failures = 0
    for i, fired_at in enumerate(fires):
        until = fires[i - 1] if i > 0 else None
        window = [
            r for r in replies
            if r.timestamp > fired_at and (until is None or r.timestamp <= until)
        ]
        if run_outcome([RoutineReply.from_message(reply.payload, reply.metadata_) for reply in window]) != "failed":
            break
        failures += 1
    return failures, fires[0]


def backoff_wait_ms(failures: int) -> int:
    """How long after the last fire the next may go out; 0 = on schedule."""
    if failures < BACKOFF_AFTER:
        return 0
    return min(BACKOFF_BASE_MS * 2 ** (failures - BACKOFF_AFTER), BACKOFF_MAX_MS)
