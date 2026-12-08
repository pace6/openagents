from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.boundary import jobs
from app.business.routine_schedule import IntervalSchedule, StoredSchedule
from app.business.routines import QueueHistory, Routine, RoutineCaller, RoutineRejected, RoutineReply, TimedReply
from app.business.scheduling import (
    BACKOFF_MAX_MS, DueJobs, DueRoutine, RoutineScheduling, Timer, TimerOperations, TimerRequest,
    backoff_wait_ms, consecutive_failed_runs,
)


NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
MILLISECONDS = int(NOW.timestamp() * 1000)
MINUTE = 60_000
CALLER = RoutineCaller("ws", True)
from tests.fakes.scheduling import MemoryMessages, MemoryQueue, MemoryTimers, MemoryWork


def test_timer_authorizes_before_delay_validation_and_cancels_only_its_workspace():
    work, timers, messages = MemoryWork(), MemoryTimers(), MemoryMessages()
    operations = TimerOperations(work, timers, messages)
    with pytest.raises(RoutineRejected) as refused:
        operations.set_timer(RoutineCaller("ws", False), TimerRequest(0, "text", "unverified"))
    assert refused.value.status == 401 and not timers.rows

    timer = operations.set_timer(CALLER, TimerRequest(1, "text", "unverified", "", "thread-id"))
    assert (timer.channel, timer.creator, timer.thread_id) == ("default", "unverified", "thread-id")
    assert operations.list_timers(CALLER, "default") == [timer]
    target = operations.timer_for_cancel(timer.id)
    with pytest.raises(RoutineRejected) as missing:
        operations.cancel_timer(RoutineCaller("another", True), target)
    assert missing.value.status == 404 and work.commits == 1
    operations.cancel_timer(CALLER, target)
    assert not operations.list_timers(CALLER, None) and work.commits == 2


@pytest.mark.parametrize("delay", [0, 86_401])
def test_timer_rejects_out_of_range_delay_without_saving(delay):
    operations = TimerOperations(MemoryWork(), MemoryTimers(), MemoryMessages())
    with pytest.raises(RoutineRejected, match="delay must be between 1 and 86400 seconds") as refused:
        operations.set_timer(CALLER, TimerRequest(delay, "text", "unverified", "nonexistent"))
    assert refused.value.status == 400
    assert not operations.timers.rows


@pytest.mark.asyncio
async def test_timer_staging_marks_refused_and_missing_posts_fired_and_leaves_the_commit_to_the_tick():
    def timer(workspace):
        return Timer(workspace, workspace, "origin", None, "openagents:agent-alpha", "Check it", 1, NOW)

    work = MemoryWork()
    timers = MemoryTimers([timer("missing"), timer("refused"), timer("allowed")])
    messages = MemoryMessages()
    assert await TimerOperations(work, timers, messages).stage_due_timers(NOW) == 3
    assert {timer.status for timer in timers.rows.values()} == {"fired"}
    chat, = messages.posts
    assert (chat.workspace, chat.room, chat.source, chat.agent, chat.content) == (
        "allowed", "origin", "system:timer", "agent-alpha", "⏰ Timer fired (set by @agent-alpha): Check it",
    )
    assert work.commits == 0


@pytest.mark.asyncio
async def test_due_job_includes_a_timer_that_becomes_due_while_opening_its_work_scope(monkeypatch):
    clock = NOW - timedelta(seconds=1)
    timer = Timer("timer", "ws", "origin", None, "openagents:agent-alpha", "Check it", 1, NOW)
    timers, messages = MemoryTimers([timer]), MemoryMessages()

    @contextmanager
    def open_tick():
        nonlocal clock
        clock = NOW
        yield SimpleNamespace(watch_expiry=lambda **_: nullcontext(), finish=lambda: None)

    async def expire_approvals():
        pass

    scheduler = DueJobs(SimpleNamespace(open=open_tick), TimerOperations(MemoryWork(), timers, messages),
                        SimpleNamespace(due_routines=lambda now: []),
                        SimpleNamespace(expired_watches=lambda now, limit: []), expire_approvals)
    monkeypatch.setattr(jobs, "_due_jobs", scheduler, raising=False)
    monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda _: clock))
    await jobs.run_due_pass()
    assert timers.get(timer.id).status == "fired"
    assert len(messages.posts) == 1


def _candidate():
    return DueRoutine(Routine("routine", "ws", "Report", "Check it", None, IntervalSchedule(10),
                             "openagents:agent-alpha", "routines:agent-alpha", NOW, "origin"),
                      NOW + timedelta(minutes=10))


def test_losing_routine_claim_still_commits_the_carried_timer_transaction():
    work = MemoryWork()
    operations = RoutineScheduling(work, MemoryQueue(work, NOW, claim=False), MemoryMessages())
    assert not operations.claim_due_routine(_candidate(), NOW)
    assert work.commits == 1


def test_due_candidate_uses_the_interval_when_the_stored_row_also_has_a_daily_minute():
    row = replace(_candidate().routine, schedule=IntervalSchedule(15), stored_schedule=StoredSchedule(None, 30, None, 15))
    store = SimpleNamespace(due=lambda now: [row])
    operations = RoutineScheduling(MemoryWork(), store, MemoryMessages())
    start = datetime.now(timezone.utc)
    candidate, = operations.due_routines(NOW)
    finish = datetime.now(timezone.utc)
    assert candidate.routine.schedule == row.schedule
    assert start + timedelta(minutes=15) <= candidate.next_fire <= finish + timedelta(minutes=15)


@pytest.mark.asyncio
@pytest.mark.parametrize("age,answered,healthy,error_type,fires", [
    (29, False, False, "error", False),
    (29, True, False, "error", False), (30, True, False, "error", True),
])
async def test_queue_wide_busy_and_failure_windows_only_apply_after_the_claim(age, answered, healthy, error_type, fires):
    work, messages = MemoryWork(), MemoryMessages()
    last = MILLISECONDS - age * MINUTE
    prior = last - 10 * MINUTE
    failed = RoutineReply(error_type, "error" if error_type == "chat" else "", "quota exhausted")
    latest_reply = RoutineReply("chat", "completed", "Ready") if healthy else failed
    history = QueueHistory((last, prior), (TimedReply(prior + 1, failed), TimedReply(last + 1, latest_reply)))
    queue = MemoryQueue(work, NOW, last_fire=last, answered=answered, history=history)
    operations = RoutineScheduling(work, queue, messages)
    candidate = _candidate()
    assert operations.claim_due_routine(candidate, NOW)
    await operations.fire_routine(candidate, NOW)
    assert queue.stamped == ([("routine", NOW)] if fires else [])
    assert work.commits == (2 if fires else 1)
    if fires:
        chat, = messages.posts
        assert (chat.room, chat.source, chat.agent, chat.source_room, chat.routine_id) == (
            "routines:agent-alpha", "system:routine", "agent-alpha", "origin", "routine",
        )
        assert "Source conversation: origin." in chat.content
        assert "workspace_get_history" in chat.content
        assert "Keep ordinary check results in this background run." in chat.content
    else:
        assert not messages.posts


def test_backoff_doubles_only_after_two_failures_and_caps():
    assert [backoff_wait_ms(n) for n in (0, 1, 2, 3, 8)] == [0, 0, 30 * MINUTE, 60 * MINUTE, BACKOFF_MAX_MS]


@pytest.mark.parametrize(("outcomes", "expected"), [
    (("failed", "ok", "failed", "failed", "failed"), 3),
    (("failed", "failed", None), 0),
    (("failed", "failed-and-ok"), 0),
])
def test_backoff_counts_consecutive_failures_only(outcomes, expected):
    fires = tuple(100 + 10 * i for i in range(len(outcomes)))
    failed = RoutineReply("chat", "error", "Provider refused")
    completed = RoutineReply("chat", "completed", "Ready")
    plain = RoutineReply("chat", "", "Ready")
    replies = []
    for fired, outcome in zip(fires, outcomes):
        if outcome in ("failed", "failed-and-ok"):
            replies.append(TimedReply(fired + 1, failed))
        if outcome in ("ok", "failed-and-ok"):
            replies.append(TimedReply(fired + 2, completed if outcome == "ok" else plain))
    assert consecutive_failed_runs(QueueHistory(fires[::-1], tuple(replies))) == (expected, fires[-1])


@pytest.mark.asyncio
async def test_due_routine_fires_ten_minutes_after_a_healthy_reply():
    work, messages = MemoryWork(), MemoryMessages()
    last = MILLISECONDS - 10 * MINUTE
    prior = last - 10 * MINUTE
    history = QueueHistory((last, prior), (
        TimedReply(prior + 1000, RoutineReply("chat", "error", "x")),
        TimedReply(last + 1000, RoutineReply("chat", "completed", "x")),
    ))
    queue = MemoryQueue(work, NOW, last_fire=last, answered=True, history=history)
    operations = RoutineScheduling(work, queue, messages)
    candidate = _candidate()
    operations.claim_due_routine(candidate, NOW)
    await operations.fire_routine(candidate, NOW)
    assert len(messages.posts) == 1
