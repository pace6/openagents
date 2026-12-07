from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.boundary import jobs
from app.business.routine_schedule import IntervalSchedule, StoredSchedule
from app.business.routines import QueueHistory, Routine, RoutineCaller, RoutineRejected, RoutineReply, TimedReply
from app.business.scheduling import (
    DueJobs, DueRoutine, RoutineScheduling, Timer, TimerCancellation, TimerOperations, TimerRequest,
)


NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
MILLISECONDS = int(NOW.timestamp() * 1000)
MINUTE = 60_000
CALLER = RoutineCaller("ws", True)


class MemoryWork:
    def __init__(self):
        self.commits = 0
        self.changed = False

    def open(self):
        self.changed = False

    def write(self):
        self.changed = True

    def commit(self):
        assert self.changed
        self.commits += 1


class MemoryTimers:
    def __init__(self, timers=()):
        self.rows = {timer.id: timer for timer in timers}

    def cancellation_target(self, timer_id):
        timer = self.rows.get(timer_id)
        return TimerCancellation(timer.id, timer.workspace, timer.status) if timer else None

    def get(self, timer_id):
        return self.rows.get(timer_id)

    def add(self, timer):
        self.rows[timer.id] = timer

    def active(self, channel):
        return [timer for timer in self.rows.values() if timer.status == "active" and (not channel or timer.channel == channel)]

    def due(self, now):
        return [timer for timer in self.rows.values() if timer.status == "active" and timer.fires_at <= now]

    def set_status(self, timer, status):
        row = self.rows[timer.id]
        assert row.workspace == timer.workspace
        self.rows[timer.id] = replace(row, status=status)


class MemoryMessages:
    def __init__(self):
        self.posts = []

    def workspace(self, workspace):
        if workspace == "missing":
            return None
        self.loaded = workspace
        return self

    def event_write_allowed(self):
        return self.loaded != "refused"

    async def stage(self, chat):
        assert self.loaded == chat.workspace
        self.posts.append(chat)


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


class MemoryQueue:
    def __init__(self, work, *, claim=True, last_fire=None, answered=False, history=QueueHistory((), ())):
        self.work = work
        self.claim = claim
        self.last = last_fire
        self.has_answer = answered
        self.history = history
        self.stamped = []

    def claim_due(self, routine_id, now, next_fire):
        assert (routine_id, now, next_fire) == ("routine", NOW, NOW + timedelta(minutes=10))
        return self.claim

    def latest_fire(self, workspace, room):
        assert (workspace, room, self.work.commits) == ("ws", "routines:agent-alpha", 1)
        return self.last

    def answered(self, workspace, room, agent, after):
        assert (agent, after) == ("agent-alpha", self.last)
        return self.has_answer

    def recent_runs(self, workspace, room, agent):
        return self.history

    def stamp_fire(self, routine_id, when):
        self.stamped.append((routine_id, when))


def _candidate():
    return DueRoutine(Routine("routine", "ws", "Report", "Check it", None, IntervalSchedule(10),
                             "openagents:agent-alpha", "routines:agent-alpha", NOW, "origin"),
                      NOW + timedelta(minutes=10))


def test_losing_routine_claim_still_commits_the_carried_timer_transaction():
    work = MemoryWork()
    operations = RoutineScheduling(work, MemoryQueue(work, claim=False), MemoryMessages())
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
@pytest.mark.parametrize("age,answered,fires", [(29, False, False), (29, True, False), (30, True, True)])
async def test_queue_wide_busy_and_failure_windows_only_apply_after_the_claim(age, answered, fires):
    work, messages = MemoryWork(), MemoryMessages()
    last = MILLISECONDS - age * MINUTE
    prior = last - 10 * MINUTE
    failed = RoutineReply("error", "", "quota exhausted")
    history = QueueHistory((last, prior), (TimedReply(prior + 1, failed), TimedReply(last + 1, failed)))
    queue = MemoryQueue(work, last_fire=last, answered=answered, history=history)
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
    else:
        assert not messages.posts
