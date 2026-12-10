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
    # [DRIVEN-PORT]: Timers.cancellation_target(timer_id)
    def cancellation_target(self, timer_id: str) -> TimerCancellation | None:
        """Concept: an agent's one-shot timer.
        Contract: returns the timer with the id, in any Workspace, with its status, and holds it for a
        later status change in this unit of work; None when there is none. No lock.
        """

    # [DRIVEN-PORT]: Timers.get(timer_id)
    def get(self, timer_id: str) -> Timer | None:
        """Concept: an agent's one-shot timer.
        Contract: returns the Workspace's timer with the id, or None. No lock.
        """

    # [DRIVEN-PORT]: Timers.add(timer)
    def add(self, timer: Timer) -> None:
        """Concept: an agent's one-shot timer.
        Contract: stages the new timer. The caller owns commit.
        """

    # [DRIVEN-PORT]: Timers.active(channel)
    def active(self, channel: str | None) -> list[Timer]:
        """Concept: an agent's one-shot timer.
        Contract: returns the Workspace's active timers, of the room when one is given, soonest first. No
        lock.
        """

    # [DRIVEN-PORT]: Timers.due(now)
    def due(self, now: datetime) -> list[Timer]:
        """Concept: an agent's one-shot timer.
        Contract: returns up to 50 active timers of any Workspace that fire at or before now, held for a
        status change in this unit of work. No lock.
        """

    # [DRIVEN-PORT]: Timers.set_status(timer, status)
    def set_status(self, timer: Timer | TimerCancellation, status: str) -> None:
        """Concept: an agent's one-shot timer.
        Contract: stages the new status of a timer this unit of work read; nothing when it is unchanged.
        The caller owns commit.
        """


class ScheduledWorkspace(Protocol):
    # [DRIVEN-PORT]: ScheduledWorkspace.event_write_allowed()
    def event_write_allowed(self) -> bool:
        """Concept: a Workspace a scheduled chat is posted in.
        Contract: answers whether the Workspace's own credential may post there as at least a member.
        """

    # [DRIVEN-PORT]: ScheduledWorkspace.stage(chat)
    async def stage(self, chat: ScheduledChat) -> None:
        """Concept: a Workspace a scheduled chat is posted in.
        Contract: stages the system chat in its room through room post staging, addressed to its agent, in
        the caller's unit of work. The caller owns commit.
        """


class ScheduledMessages(Protocol):
    # [DRIVEN-PORT]: ScheduledMessages.workspace(workspace)
    def workspace(self, workspace: str) -> ScheduledWorkspace | None:
        """Concept: the Workspaces scheduled chats are posted in.
        Contract: returns the Workspace with the id, or None. No lock.
        """


class TimerPort(Protocol):
    # [DRIVING-PORT]: TimerPort.timer_for_cancel(timer_id)
    def timer_for_cancel(self, timer_id: str) -> TimerCancellation:
        """Use case: G3.3.
        Concept: the timer a cancel request names.
        Contract: returns the timer with the id, in any Workspace, with its status; it refuses a missing
        one (404). Boundary (app/boundary/routines.py) calls it.
        """

    # [DRIVING-PORT]: TimerPort.set_timer(caller, request)
    def set_timer(self, caller: RoutineCaller, request: TimerRequest) -> Timer:
        """Use case: G3.1.
        Concept: an agent setting a one-shot timer.
        Contract: in one unit of work, saves a timer that fires after the delay in the room, "default"
        when none or an empty one is named, keeping the given source, message and thread id, and commits;
        returns it. It refuses, in order, a missing Workspace (404), bad credentials (401) and a delay
        outside 1 to 86400 seconds (400). Any error rolls back. Routers
        (app/routers/timers.py) call it.
        """

    # [DRIVING-PORT]: TimerPort.list_timers(caller, channel)
    def list_timers(self, caller: RoutineCaller, channel: str | None) -> list[Timer]:
        """Use case: G3.2.
        Concept: the Workspace's active timers.
        Contract: returns the active timers, of the room when one is given, soonest first. It refuses a
        missing Workspace (404) and bad credentials (401). Routers (app/routers/timers.py) call it.
        """

    # [DRIVING-PORT]: TimerPort.cancel_timer(caller, timer)
    def cancel_timer(self, caller: RoutineCaller, timer: TimerCancellation) -> None:
        """Use case: G3.3.
        Concept: an agent cancelling a timer.
        Contract: in one unit of work, marks the timer cancelled and commits. It decides from the status
        `timer_for_cancel` read and stages against that read, so two callers that both read it active can
        each cancel it. It refuses a missing Workspace (404), bad credentials (401), a timer of another
        Workspace (404) and one that is not active (400, naming the status read). Any error rolls back. Boundary (app/boundary/routines.py) calls it.
        """

    async def stage_due_timers(self, now: datetime) -> int:
        """Marks the due timers fired and stages each one's chat in its room, logging a failed post; returns
        how many were due. The caller owns commit. Only the due job calls it.
        """


class RoutineSchedulePort(Protocol):
    def due_routines(self, now: datetime) -> list[DueRoutine]:
        """The due routines with their next fire time. Only the due job calls it."""

    def claim_due_routine(self, candidate: DueRoutine, now: datetime) -> bool:
        """Moves a due routine to its next fire in its own commit; answers whether this call claimed it.
        Only the due job calls it.
        """

    async def fire_routine(self, candidate: DueRoutine, now: datetime) -> None:
        """Posts the routine's chat in its queue room and stamps the fire, unless the last run is still
        unanswered and not stuck, or repeated failures back it off. Only the due job calls it.
        """


class DueTick(Protocol):
    # [DRIVEN-PORT]: DueTick.watch_expiry(*, protect_timer_writes)
    def watch_expiry(self, *, protect_timer_writes: bool) -> AbstractContextManager[None]:
        """Concept: one pass of the due job, in one session.
        Contract: opens the watch scope on the pass's session for watch expiry. When a watch failure leaves
        the session needing a rollback while protect_timer_writes is set, it keeps the failure to raise
        after finish has committed the timer writes.
        """

    # [DRIVEN-PORT]: DueTick.finish()
    def finish(self) -> None:
        """Concept: one pass of the due job, in one session.
        Contract: commits the pass's session, then raises a watch failure kept by watch_expiry.
        """


class DuePassWork(Protocol):
    # [DRIVEN-PORT]: DuePassWork.open()
    def open(self) -> AbstractContextManager[DueTick]:
        """Concept: one pass of the due job, in one session.
        Contract: opens a new session for the pass, with a scope bound to no Workspace, and closes it when
        the pass ends.
        """


class DueJobPort(Protocol):
    # [DRIVING-PORT]: DueJobPort.run_due_tick(clock)
    async def run_due_tick(self, clock: Callable[[], datetime]) -> None:
        """Use case: G3.4, E1.7, D4.7, E2.7.
        Concept: one pass of the scheduler over what has fallen due: timers, routines, watches and approval
        requests.
        Contract: opens the pass's own session, then reads the cutoff from the clock. In order:
        1. Timers: stages up to 50 active timers due by the cutoff, of any Workspace, without claiming or
           ordering them. Each is marked fired before its Workspace is looked up; a missing Workspace skips
           the post. The post is a `system:timer` chat in the timer's room, addressed to the agent that set
           the timer, staged through Room's message staging when the Workspace's shared credential may
           write an event. A refused or failed post is logged and the batch goes on, so a timer can be
           fired with no message.
        2. Routines: takes up to 50 active routines due by the cutoff, without ordering them. For each, a
           claim moves a routine that is still active and due to its next fire, in a commit of its own,
           even when nothing matched; the first claim's commit also saves the timer writes. Only the claim
           that matched fires the routine: a missing Workspace skips it; a previous fire in its queue room
           less than 30 minutes old and not yet answered by the assigned agent makes it wait; two or more
           failed runs in a row back it off 30 minutes from the latest failed fire, doubling with each
           further failure up to six hours. A fire is a `system:routine` chat in the queue room, addressed
           to the assigned agent, carrying the routine id, the agent and the source room, staged through
           Room's message staging; the chat and the routine's fire time commit together, and a refused or
           failed post is logged while the fire time is still saved. A skipped or failed fire leaves the
           claim committed.
        3. Watches: closes up to 50 active watches whose expiry has come, of any Workspace, without
           ordering, locking or claiming them (`WatchPort.expire_watch`). When timer writes were staged and
           no routine was due, the first expiry's commit saves the timer writes, and the watch writes use a
           savepoint, so a refused or failed expiry keeps the timer writes and their pending effects. A
           failure stops the remaining expiries; it is logged and the pass goes on.
        4. Approvals: expires due pending approval requests on a separate session; a failure is logged.
        Then it commits the pass's session, which saves any timer writes no earlier commit saved. A watch
        failure kept for after that commit is raised then.
        Neither a timer nor a routine fire invokes a hosted agent directly: the agent finds the committed
        message as any other. Boundary (app/boundary/jobs.py) calls it, from the scheduler's trigger.
        Not guaranteed: that no other scheduler handles the same due timers or watches; one fire per due
        timer when two passes overlap.
        """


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
