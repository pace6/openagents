"""One-shot timers and the Routine operations driven by each scheduler tick."""

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import ClassVar, Protocol
from uuid import uuid4

from app.business.conversations import UnitOfWork
from app.business.routine_schedule import compute_next_fires_at
from app.business.routines import ROUTINE_STUCK_MS, QueueHistory, Routine, RoutineCaller, RoutineRejected, Routines, run_outcome
from app.business.watches import DEFAULT_EXPIRY_BATCH, WatchPort, expire_watch_batch


logger = logging.getLogger(__name__)
MAX_DELAY = 86_400
BACKOFF_AFTER = 2
BACKOFF_BASE_MS = 30 * 60 * 1000
BACKOFF_MAX_MS = 6 * 60 * 60 * 1000


@dataclass(frozen=True)
class TimerRequest:
    delay: int
    message: str
    source: str
    channel: str | None = None
    thread_id: str | None = None


@dataclass(frozen=True)
class Timer:
    id: str
    workspace: str
    channel: str
    thread_id: str | None
    creator: str
    message: str
    delay: int
    fires_at: datetime
    status: str = "active"
    created_at: datetime | None = None


@dataclass(frozen=True)
class TimerPost:
    workspace: str
    room: str
    agent: str
    content: str
    source: ClassVar[str] = "system:timer"


@dataclass(frozen=True)
class RoutinePost:
    workspace: str
    room: str
    agent: str
    content: str
    routine_id: str
    source_room: str | None
    source: ClassVar[str] = "system:routine"


ScheduledChat = TimerPost | RoutinePost


@dataclass(frozen=True)
class DueRoutine:
    routine: Routine
    next_fire: datetime


@dataclass(frozen=True)
class TimerCancellation:
    id: str
    workspace: str
    status: str


class Timers(Protocol):
    def cancellation_target(self, timer_id: str) -> TimerCancellation | None: ...
    def get(self, timer_id: str) -> Timer | None: ...
    def add(self, timer: Timer) -> None: ...
    def active(self, channel: str | None) -> list[Timer]: ...
    def due(self, now: datetime) -> list[Timer]: ...
    def set_status(self, timer: Timer | TimerCancellation, status: str) -> None: ...


class ScheduledWorkspace(Protocol):
    def event_write_allowed(self) -> bool: ...
    async def stage(self, chat: ScheduledChat) -> None: ...


class ScheduledMessages(Protocol):
    def workspace(self, workspace: str) -> ScheduledWorkspace | None: ...


class TimerPort(Protocol):
    def timer_for_cancel(self, timer_id: str) -> TimerCancellation: ...
    def set_timer(self, caller: RoutineCaller, request: TimerRequest) -> Timer: ...
    def list_timers(self, caller: RoutineCaller, channel: str | None) -> list[Timer]: ...
    def cancel_timer(self, caller: RoutineCaller, timer: TimerCancellation) -> None: ...
    async def stage_due_timers(self, now: datetime) -> int: ...


class RoutineSchedulePort(Protocol):
    def due_routines(self, now: datetime) -> list[DueRoutine]: ...
    def claim_due_routine(self, candidate: DueRoutine, now: datetime) -> bool: ...
    async def fire_routine(self, candidate: DueRoutine, now: datetime) -> None: ...


class DueTick(Protocol):
    def watch_expiry(self, *, protect_timer_writes: bool) -> AbstractContextManager[None]: ...
    def finish(self) -> None: ...


class DuePassWork(Protocol):
    def open(self) -> AbstractContextManager[DueTick]: ...


class DueJobPort(Protocol):
    async def run_due_tick(self, clock: Callable[[], datetime]) -> None: ...


class DueJobs:
    def __init__(self, work: DuePassWork, timers: TimerPort, routines: RoutineSchedulePort, watches: WatchPort,
                 expire_approvals: Callable[[], Awaitable[None]]):
        self.work = work
        self.timers = timers
        self.routines = routines
        self.watches = watches
        self.expire_approvals = expire_approvals

    async def run_due_tick(self, clock: Callable[[], datetime]) -> None:
        with self.work.open() as tick:
            now = clock()
            staged_timers = await self.timers.stage_due_timers(now)
            candidates = self.routines.due_routines(now)
            for candidate in candidates:
                if self.routines.claim_due_routine(candidate, now):
                    await self.routines.fire_routine(candidate, now)

            try:
                with tick.watch_expiry(protect_timer_writes=bool(staged_timers and not candidates)):
                    await expire_watch_batch(self.watches, now, DEFAULT_EXPIRY_BATCH)
            except Exception:
                logger.exception("Watch expiry failed")

            try:
                await self.expire_approvals()
            except Exception:
                logger.exception("Approval expiry failed")

            tick.finish()


def _workspace(caller: RoutineCaller, missing: str) -> str:
    if caller.workspace is None:
        raise RoutineRejected(404, missing)
    if not caller.allowed:
        raise RoutineRejected(401, "Invalid credentials")
    return caller.workspace


async def _stage(workspace: ScheduledWorkspace, chat: ScheduledChat) -> None:
    if not workspace.event_write_allowed():
        logger.warning("auth: rejected unauthorized/insufficient-role event for workspace %s", chat.workspace)
        raise RoutineRejected(403, "rejected by guard")
    await workspace.stage(chat)


class TimerOperations:
    def __init__(self, work: UnitOfWork, timers: Timers, messages: ScheduledMessages):
        self.work = work
        self.timers = timers
        self.messages = messages

    def timer_for_cancel(self, timer_id: str) -> TimerCancellation:
        timer = self.timers.cancellation_target(timer_id)
        if timer is None:
            raise RoutineRejected(404, "Timer not found")
        return timer

    def set_timer(self, caller: RoutineCaller, request: TimerRequest) -> Timer:
        workspace = _workspace(caller, "Network not found")
        if not 1 <= request.delay <= MAX_DELAY:
            raise RoutineRejected(400, f"delay must be between 1 and {MAX_DELAY} seconds")
        fires_at = datetime.now(timezone.utc) + timedelta(seconds=request.delay)
        timer = Timer(str(uuid4()), workspace, request.channel or "default", request.thread_id,
                      request.source, request.message, request.delay, fires_at)
        self.work.open()
        try:
            self.work.write()
            self.timers.add(timer)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return self.timers.get(timer.id)

    def list_timers(self, caller: RoutineCaller, channel: str | None) -> list[Timer]:
        _workspace(caller, "Network not found")
        return self.timers.active(channel)

    def cancel_timer(self, caller: RoutineCaller, timer: TimerCancellation) -> None:
        workspace = _workspace(caller, "Workspace not found")
        if timer.workspace != workspace:
            raise RoutineRejected(404, "Timer not found")
        if timer.status != "active":
            raise RoutineRejected(400, f"Timer is already {timer.status}")
        self.work.open()
        try:
            self.work.write()
            self.timers.set_status(timer, "cancelled")
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise

    async def stage_due_timers(self, now: datetime) -> int:
        due = self.timers.due(now)
        for timer in due:
            self.timers.set_status(timer, "fired")
            workspace = self.messages.workspace(timer.workspace)
            if workspace is None:
                continue
            agent = timer.creator.replace("openagents:", "")
            chat = TimerPost(timer.workspace, timer.channel, agent, f"⏰ Timer fired (set by @{agent}): {timer.message}")
            try:
                await _stage(workspace, chat)
            except Exception:
                logger.exception("Timer fire failed for %s", timer.id)
        return len(due)


def consecutive_failed_runs(history: QueueHistory) -> tuple[int, int | None]:
    failures = 0
    for index, fired_at in enumerate(history.fires):
        until = history.fires[index - 1] if index else None
        replies = [item.reply for item in history.replies
                   if item.timestamp > fired_at and (until is None or item.timestamp <= until)]
        if run_outcome(replies) != "failed":
            break
        failures += 1
    return failures, history.fires[0] if history.fires else None


def backoff_wait_ms(failures: int) -> int:
    if failures < BACKOFF_AFTER:
        return 0
    return min(BACKOFF_BASE_MS * 2 ** (failures - BACKOFF_AFTER), BACKOFF_MAX_MS)


def _routine_content(routine: Routine) -> str:
    content = f'Routine "{routine.name}" fired: {routine.message}'
    if routine.context:
        content = f'**Routine Context for "{routine.name}"**\n\n{routine.context}\n\n---\n\n{content}'
    if routine.source_channel_name:
        content += (
            f"\n\nSource conversation: {routine.source_channel_name}. "
            "Read recent messages there with workspace_get_history (or the workspace history API) "
            "before starting, and incorporate relevant team corrections to this task. "
            "Save agreed corrections with workspace_update_routine so future runs retain them. "
            "Keep ordinary check results in this background run. "
            "If a meaningful result, approval, or login is needed, send one concise "
            "message to the source conversation using workspace messaging. "
            "Use workspace_list_routines and workspace_update_routine when the team changes the instructions."
        )
    return content


class RoutineScheduling:
    def __init__(self, work: UnitOfWork, routines: Routines, messages: ScheduledMessages):
        self.work = work
        self.routines = routines
        self.messages = messages

    def due_routines(self, now: datetime) -> list[DueRoutine]:
        candidates = []
        for row in self.routines.due(now):
            schedule = row.schedule
            if schedule is None:
                # v80's daily-time computation rejects a missing hour or minute.
                raise TypeError("Due routine has no complete schedule")
            next_fire = compute_next_fires_at(schedule.hour, schedule.minute, schedule.days, schedule.interval_minutes,
                                              tz=row.timezone)
            candidates.append(DueRoutine(row, next_fire))
        return candidates

    def claim_due_routine(self, candidate: DueRoutine, now: datetime) -> bool:
        self.work.open()
        try:
            self.work.write()
            claimed = self.routines.claim_due(candidate.routine.id, now, candidate.next_fire)
            self.work.commit()
            return claimed
        except Exception:
            self.work.rollback()
            raise

    async def fire_routine(self, candidate: DueRoutine, now: datetime) -> None:
        routine = candidate.routine
        workspace, room = routine.workspace, routine.channel_name
        target = self.messages.workspace(workspace)
        if target is None:
            return
        agent = routine.created_by.replace("openagents:", "")
        now_ms = int(now.timestamp() * 1000)
        last_fire = self.routines.latest_fire(workspace, room)
        if last_fire is not None:
            answered = self.routines.answered(workspace, room, agent, last_fire)
            if not answered and now_ms - last_fire < ROUTINE_STUCK_MS:
                return
            failures, failed_at = consecutive_failed_runs(self.routines.recent_runs(workspace, room, agent))
            wait = backoff_wait_ms(failures)
            if wait and failed_at and now_ms - failed_at < wait:
                logger.info("Routine %s backing off: %d failed runs in a row, next try in %ds",
                            routine.id, failures, (wait - (now_ms - failed_at)) // 1000)
                return
        self.work.open()
        try:
            self.work.write()
            try:
                await _stage(target, RoutinePost(workspace, room, agent, _routine_content(routine), routine.id,
                                                 routine.source_channel_name))
            except Exception:
                logger.exception("Routine fire failed for %s", routine.id)
            if routine.last_fired_at != now:
                self.routines.stamp_fire(routine.id, now)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
