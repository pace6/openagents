from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import PendingRollbackError

from app.boundary import jobs
from app.business.routine_schedule import IntervalSchedule, StoredSchedule
from app.business.watches import WatchEnrollment, WatchOperations, WatchRecord, WatchSubject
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
from tests.fakes.watches import MemoryWatchPorts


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


def test_timer_cancel_uses_the_active_capture_even_after_another_cancel_commits():
    work, timers = MemoryWork(), MemoryTimers()
    operations = TimerOperations(work, timers, MemoryMessages())
    timer = operations.set_timer(CALLER, TimerRequest(60, "Check the report", "openagents:agent-alpha"))
    earlier = operations.timer_for_cancel(timer.id)
    later = operations.timer_for_cancel(timer.id)

    operations.cancel_timer(CALLER, earlier)
    assert timers.get(timer.id).status == "cancelled"
    operations.cancel_timer(CALLER, later)

    assert timers.get(timer.id).status == "cancelled" and work.commits == 3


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
    effects = []
    timer = Timer("timer", "ws", "origin", None, "openagents:agent-alpha", "Check it", 1, NOW)
    timers, messages = MemoryTimers([timer]), MemoryMessages()

    @contextmanager
    def open_tick():
        nonlocal clock
        clock = NOW
        yield SimpleNamespace(watch_expiry=lambda **_: nullcontext(), finish=lambda: effects.append("finish"))

    async def expire_approvals():
        effects.append("expire approvals")

    scheduler = DueJobs(SimpleNamespace(open=open_tick), TimerOperations(MemoryWork(), timers, messages),
                        SimpleNamespace(due_routines=lambda now: []),
                        SimpleNamespace(expired_watches=lambda now, limit: []), expire_approvals)
    monkeypatch.setattr(jobs, "_due_jobs", scheduler, raising=False)
    monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda _: clock))
    await jobs.run_due_pass()
    assert timers.get(timer.id).status == "fired"
    assert len(messages.posts) == 1
    assert effects == ["expire approvals", "finish"]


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


@pytest.mark.asyncio
async def test_due_tick_logs_watch_failure_and_finishes_the_carried_work(caplog, monkeypatch):
    steps = []
    ports = MemoryWatchPorts()
    enrollment = WatchEnrollment("ws", "watcher", "origin", WatchSubject("thread", "work"), None, NOW, 2)
    ports.rows["watch"] = ports.persisted["watch"] = WatchRecord("watch", enrollment, 0, "active")
    ports.errors["origin"] = RuntimeError("Watch insert failed")
    broken = PendingRollbackError("Watch could not be reloaded after the failed insert")
    load = ports.get

    def read_watch(watch_id):
        if ports.steps[-1:] == ["stage"]:
            steps.append(("reread", watch_id))
            raise broken
        return load(watch_id)

    monkeypatch.setattr(ports, "get", read_watch)
    watches = WatchOperations(ports, ports, ports, ports, ports, ports, *ports.shared)

    @contextmanager
    def watch_expiry(*, protect_timer_writes):
        steps.append(("watch expiry", protect_timer_writes))
        yield

    @contextmanager
    def open_tick():
        yield SimpleNamespace(watch_expiry=watch_expiry, finish=lambda: steps.append("finish"))

    async def stage_timers(now):
        steps.append("stage timer")
        return 1

    async def expire_approvals():
        steps.append("approvals")

    scheduler = DueJobs(
        SimpleNamespace(open=open_tick),
        SimpleNamespace(stage_due_timers=stage_timers),
        SimpleNamespace(due_routines=lambda now: []),
        watches,
        expire_approvals,
    )
    await scheduler.run_due_tick(lambda: NOW)

    assert steps == ["stage timer", ("watch expiry", True), ("reread", "watch"), "approvals", "finish"]
    record, = (entry for entry in caplog.records if entry.getMessage() == "Watch expiry failed")
    assert record.exc_info[1] is broken
    assert ports.steps == ["expired", "stage"] and not ports.messages


@pytest.mark.asyncio
async def test_due_timer_stages_the_fire_for_each_writer_that_already_loaded_it(monkeypatch):
    timer = Timer("timer", "ws", "origin", None, "openagents:agent-alpha", "Inspect the queue", 60, NOW)
    timers, messages = MemoryTimers([timer]), MemoryMessages()
    monkeypatch.setattr(timers, "due", lambda _: [timer])
    operations = TimerOperations(MemoryWork(), timers, messages)

    await operations.stage_due_timers(NOW)
    await operations.stage_due_timers(NOW)

    assert [post.source for post in messages.posts] == ["system:timer", "system:timer"]


@pytest.mark.asyncio
async def test_routine_fire_loads_workspace_before_checking_its_queue(monkeypatch):
    work, messages = MemoryWork(), MemoryMessages()
    queue = MemoryQueue(work, NOW)
    operations = RoutineScheduling(work, queue, messages)
    candidate = _candidate()
    assert operations.claim_due_routine(candidate, NOW)
    absent = False
    get_workspace = messages.workspace

    def read_workspace(workspace):
        return None if absent else get_workspace(workspace)

    def check_queue(workspace, room):
        nonlocal absent
        absent = True
        return None

    monkeypatch.setattr(messages, "workspace", read_workspace)
    monkeypatch.setattr(queue, "latest_fire", check_queue)
    await operations.fire_routine(candidate, NOW)

    post, = messages.posts
    assert post.routine_id == candidate.routine.id
    assert queue.stamped == [(candidate.routine.id, NOW)]


@pytest.mark.asyncio
async def test_routine_fire_stamps_a_refused_post_after_committing_its_claim(monkeypatch):
    work, messages = MemoryWork(), MemoryMessages()
    queue = MemoryQueue(work, NOW)
    operations = RoutineScheduling(work, queue, messages)
    candidate = _candidate()
    monkeypatch.setattr(messages, "event_write_allowed", lambda: False)

    assert operations.claim_due_routine(candidate, NOW)
    await operations.fire_routine(candidate, NOW)

    assert not messages.posts
    assert queue.stamped == [(candidate.routine.id, NOW)]
    assert work.commits == 2


@pytest.mark.asyncio
async def test_due_tick_runs_only_the_candidate_that_wins_its_claim():
    candidate = _candidate()
    outcomes = iter((True, False))
    steps = []

    @contextmanager
    def watch_expiry(*, protect_timer_writes):
        steps.append(("expire", protect_timer_writes))
        yield

    @contextmanager
    def open_tick():
        yield SimpleNamespace(watch_expiry=watch_expiry, finish=lambda: None)

    async def stage_timers(now):
        steps.append("stage timer")
        return 1

    def claim(picked, now):
        assert picked == candidate
        won = next(outcomes)
        steps.append(("claim and commit", won))
        return won

    async def fire(candidate, now):
        steps.append(("fire", candidate.routine.id))

    async def expire_approvals():
        pass

    scheduler = DueJobs(
        SimpleNamespace(open=open_tick), SimpleNamespace(stage_due_timers=stage_timers),
        SimpleNamespace(due_routines=lambda now: [candidate], claim_due_routine=claim,
                        fire_routine=fire),
        SimpleNamespace(expired_watches=lambda now, limit: []), expire_approvals,
    )
    await scheduler.run_due_tick(lambda: NOW)
    await scheduler.run_due_tick(lambda: NOW)
    assert steps == [
        "stage timer", ("claim and commit", True), ("fire", candidate.routine.id), ("expire", False),
        "stage timer", ("claim and commit", False), ("expire", False),
    ]


@pytest.mark.asyncio
async def test_routine_fire_without_a_source_omits_source_conversation_guidance():
    work, messages = MemoryWork(), MemoryMessages()
    queue = MemoryQueue(work, NOW)
    operations = RoutineScheduling(work, queue, messages)
    candidate = _candidate()
    candidate = replace(candidate, routine=replace(candidate.routine, source_channel_name=None,
                                                     context="Use the saved instructions."))
    assert operations.claim_due_routine(candidate, NOW)
    await operations.fire_routine(candidate, NOW)

    post, = messages.posts
    assert post.source_room is None
    assert post.content.startswith('**Routine Context for "Report"**\n\nUse the saved instructions.\n\n---\n\n'
                                   'Routine "Report" fired: Check it')
    assert "Source conversation:" not in post.content


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["stamp", "commit"])
async def test_routine_fire_leaves_claim_committed_and_rolls_back_a_failed_post(monkeypatch, failure):
    work, messages = MemoryWork(), MemoryMessages()
    queue = MemoryQueue(work, NOW)
    operations = RoutineScheduling(work, queue, messages)
    candidate = _candidate()
    assert operations.claim_due_routine(candidate, NOW)
    rolled_back = []

    def fail(*_):
        raise RuntimeError("routine post transaction rejected")

    monkeypatch.setattr(work, "rollback", lambda: rolled_back.append(True), raising=False)
    if failure == "stamp":
        monkeypatch.setattr(queue, "stamp_fire", fail)
    else:
        monkeypatch.setattr(work, "commit", fail)

    with pytest.raises(RuntimeError, match="routine post transaction rejected"):
        await operations.fire_routine(candidate, NOW)
    assert len(messages.posts) == 1
    assert work.commits == 1
    assert rolled_back == [True]
