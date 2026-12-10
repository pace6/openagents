"""Routine agreement, control and readback through module-owned ports."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from app.business.access import WorkspaceCredentials, WorkspaceRef, WorkspaceRequestAccess
from app.business.conversations import UnitOfWork
from app.business.room_names import PERSONAL_ONLY
from app.business.rooms import RoomDraft, RoomStore
from app.business.shared_facts import Agents
from app.business.routine_schedule import (
    IntervalSchedule, RoutineSchedule, RoutineScheduleInput, ScheduleRejected, StoredSchedule, compute_next_fires_at, describe_schedule,
    revise_schedule, validate_schedule, validate_timezone,
)


ROUTINE_STUCK_MS = 30 * 60 * 1000
_ANSWERS = ("chat", "error")
_FAILED = frozenset({"failed", "error", "errored"})


class RoutineRejected(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class PersonalRoutineAgent(RoutineRejected):
    def __init__(self):
        super().__init__(403, PERSONAL_ONLY)


@dataclass(frozen=True)
class RoutineCaller:
    workspace: str | None
    allowed: bool


class RoutineRequestPort(Protocol):
    # [DRIVING-PORT]: RoutineRequestPort.authorize_request(workspace, credentials)
    def authorize_request(self, workspace: WorkspaceRef | None, credentials: WorkspaceCredentials) -> RoutineCaller:
        """Use case: E1.2.
        Concept: the caller of a routine request.
        Contract: returns the Workspace's id and whether the credentials may make a request there; no
        Workspace and not allowed when the Workspace is missing. It refuses nothing itself. Boundary
        (app/boundary/routines.py) calls it.
        """


class RoutineRequestOperations:
    def __init__(self, access: WorkspaceRequestAccess):
        self.access = access

    def authorize_request(self, workspace, credentials):
        if workspace is None:
            return RoutineCaller(None, False)
        return RoutineCaller(str(workspace.id), self.access.request_allowed(workspace, credentials))


@dataclass(frozen=True)
class CreateRoutine:
    name: str
    message: str
    source: str
    schedule: RoutineScheduleInput
    context: str | None = None
    conversation_history: str | None = None
    source_channel: str | None = None
    channel: str | None = None
    thread_id: str | None = None
    # IANA name for the clock hour and minute are on; None = UTC.
    timezone: str | None = None


@dataclass(frozen=True)
class EditRoutine:
    routine_id: str
    schedule: RoutineScheduleInput
    name: str | None = None
    message: str | None = None
    context: str | None = None
    conversation_history: str | None = None
    source: str | None = None
    source_channel: str | None = None
    status: str | None = None
    timezone: str | None = None


@dataclass(frozen=True)
class Routine:
    """A routine as Routines reads it. Its schedule is complete (daily or interval) when the row has one,
    an interval winning over daily fields that concurrent edits left behind; otherwise it carries the
    stored fields, and a complete schedule must match them. The full and shared views return the stored
    fields unchanged. A row without a complete schedule stays readable, but an edit that must describe or
    calculate its schedule fails.
    """

    id: str
    workspace: str
    name: str
    message: str
    context: str | None
    schedule: RoutineSchedule | None
    created_by: str
    channel_name: str
    next_fires_at: datetime
    source_channel_name: str | None = None
    thread_id: str | None = None
    status: str = "active"
    timezone: str | None = "UTC"
    last_fired_at: datetime | None = None
    created_at: datetime | None = None
    stored_schedule: StoredSchedule | None = None

    def __post_init__(self) -> None:
        if self.stored_schedule is None:
            if self.schedule is None:
                raise ValueError("A routine requires a schedule or stored schedule fields")
        elif self.schedule != self.stored_schedule.effective():
            raise ValueError("The routine schedule must match the stored schedule fields")

    @property
    def schedule_fields(self) -> RoutineSchedule | StoredSchedule:
        if self.stored_schedule is not None:
            return self.stored_schedule
        assert self.schedule is not None
        return self.schedule


@dataclass(frozen=True)
class CancelRoutine:
    routine: Routine


@dataclass(frozen=True)
class QueueRoutine:
    routine_id: str


@dataclass(frozen=True)
class RoutineReply:
    message_type: str | None
    status: str
    content: str

    @classmethod
    def from_message(cls, payload: dict | None, metadata: dict | None) -> "RoutineReply":
        body = payload if isinstance(payload, dict) else {}
        status = next((str(fields["status_kind"]).strip().lower()
                       for fields in (body, metadata) if isinstance(fields, dict) and fields.get("status_kind")), "")
        return cls(body.get("message_type", "chat"), status, str(body.get("content") or ""))


@dataclass(frozen=True)
class RoutineFire:
    id: str
    timestamp: int
    channel_name: str
    next_fire: int | None
    replies: list[RoutineReply]


@dataclass(frozen=True)
class RoutineRun:
    id: str
    started_at: int
    status: str
    summary: str | None
    channel_name: str


@dataclass(frozen=True)
class ListedRoutine:
    routine: Routine
    latest_run: RoutineRun | None


@dataclass(frozen=True)
class RoutineSummary:
    id: str
    name: str
    status: str
    schedule: RoutineSchedule | StoredSchedule
    timezone: str | None
    next_fires_at: datetime
    last_fired_at: datetime | None


@dataclass(frozen=True)
class TimedReply:
    timestamp: int
    reply: RoutineReply


@dataclass(frozen=True)
class QueueHistory:
    fires: tuple[int, ...]
    replies: tuple[TimedReply, ...]


class Routines(Protocol):
    # [DRIVEN-PORT]: Routines.get(routine_id)
    def get(self, routine_id: str) -> Routine | None:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns the Workspace's routine with the id, any status, or None. No lock.
        """

    # [DRIVEN-PORT]: Routines.for_cancel(routine_id)
    def for_cancel(self, routine_id: str) -> Routine | None:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns the routine with the id in any Workspace, or None. No lock.
        """

    # [DRIVEN-PORT]: Routines.lock_for_run(routine_id)
    def lock_for_run(self, routine_id: str) -> Routine | None:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns the Workspace's routine with the id, locked until commit, or None.
        """

    # [DRIVEN-PORT]: Routines.save(routine, *, previous, supplied)
    def save(self, routine: Routine, *, previous: Routine | None = None,
             supplied: tuple[str, ...] = ()) -> None:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: without previous, stages a new routine; with it, stages only the fields that differ from
        previous, and marks the row changed when supplied names fields the request assigned. The caller
        owns commit.
        """

    # [DRIVEN-PORT]: Routines.list(status, channel)
    def list(self, status: str | None, channel: str | None) -> list[Routine]:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns the Workspace's routines of the status, or every one not cancelled, whose source
        or queue room is the channel when one is given, soonest next fire first. No lock.
        """

    # [DRIVEN-PORT]: Routines.for_source_room(channel)
    def for_source_room(self, channel: str) -> list[Routine]:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns the Workspace's routines not cancelled whose source room is the channel, oldest
        first. No lock.
        """

    # [DRIVEN-PORT]: Routines.runs(routine, limit)
    def runs(self, routine: Routine, limit: int) -> list[RoutineFire]:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns the routine's latest fires, up to the limit, each with the time of the next fire
        in its room and up to 100 replies of the routine's agent between them. No lock.
        """

    # [DRIVEN-PORT]: Routines.due(now)
    def due(self, now: datetime) -> list[Routine]:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns up to 50 active routines of any Workspace whose next fire is at or before now.
        No lock.
        """

    # [DRIVEN-PORT]: Routines.claim_due(routine_id, now, next_fire)
    def claim_due(self, routine_id: str, now: datetime, next_fire: datetime) -> bool:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: moves an active routine that is still due to its next fire, and answers whether this call
        moved it, so only one claimer fires it. The caller owns commit.
        """

    # [DRIVEN-PORT]: Routines.latest_fire(workspace, room)
    def latest_fire(self, workspace: str, room: str) -> int | None:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns the time of the newest routine fire in the room, or None. No lock.
        """

    # [DRIVEN-PORT]: Routines.answered(workspace, room, agent, after)
    def answered(self, workspace: str, room: str, agent: str, after: int) -> bool:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: answers whether the agent posted a chat message in the room after the time. No lock.
        """

    # [DRIVEN-PORT]: Routines.recent_runs(workspace, room, agent)
    def recent_runs(self, workspace: str, room: str, agent: str) -> QueueHistory:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: returns the times of the room's newest 8 routine fires and the agent's replies since the
        oldest of them. No lock.
        """

    # [DRIVEN-PORT]: Routines.stamp_fire(routine_id, when)
    def stamp_fire(self, routine_id: str, when: datetime) -> None:
        """Concept: a routine, its schedule and the runs it fired.
        Contract: stages the routine's last fire time. The caller owns commit.
        """


class RoutineContext(Protocol):
    # [DRIVEN-PORT]: RoutineContext.prepare(name, message, schedule, history)
    async def prepare(self, name: str, message: str, schedule: str, history: str | None) -> str:
        """Concept: the instructions an agent receives each time its routine fires.
        Contract: returns instructions the model writes from the routine's name, task, schedule and the
        conversation history; the plain fallback text when no model key is set or the model fails.
        """


class RoutinePort(Protocol):
    # [DRIVING-PORT]: RoutinePort.agree_routine(caller, agreement)
    async def agree_routine(self, caller: RoutineCaller, agreement: CreateRoutine | EditRoutine) -> Routine:
        """Use case: E1.2.
        Concept: an agent's agreement to do a task on a schedule, created or edited.
        Contract: in one unit of work, creates the routine for the source agent, or edits it, and commits;
        returns the saved routine. Creation needs exactly one schedule: an interval of 1 to 1440 minutes
        with no weekdays, or a daily hour (0 to 23) and minute (0 to 59) in the routine's IANA time zone
        (UTC when omitted) with an optional nonempty weekday list, Monday 0 to Sunday 6. An edit may take
        the stored hour, minute and weekdays for an omitted daily field, and refuses a cancelled routine
        and a status other than active or paused. Creation and an owner edit need an agent source. On
        create an empty `source_channel` uses the legacy room hint, which links only an existing,
        undeleted room outside `routine:` and `routines:`; on edit an omitted or null one keeps the link;
        every other named room must pass the same checks (400). Neither room membership nor a Sharing
        grant is required.
        The assigned agent's queue is `routines:<agent>`, reused when it exists; a new queue is active and
        public, titled with the agent, which is its master and first member, staged through Room's storage
        port in this unit of work with no Room lifecycle event or notification. When reassignment needs a
        new queue, the name, task and source room changes are staged first, flushed with the queue, then
        the first membership is staged; generated context is awaited after those writes with the
        transaction open.
        Context is generated when the supplied one is empty on create, or when an edit changes the task and
        supplies none; an explicitly supplied context, an empty one included, is used as given, and a
        rename or reschedule rewrites only a context that exactly matches the old fallback; an unavailable
        or failing provider gives the fallback. An edit trims name and task changes and ignores blank
        ones. A changed schedule, a paused routine made active, or a daily routine's changed time zone
        computes a new next fire in that zone, stored in UTC; every other edit keeps it. It writes only the
        columns whose values differ from the row as read; a supplied status, context or source room marks
        the row for a panel refresh on commit. It refuses a missing Workspace (404), bad credentials (401), a missing or
        cancelled routine (404, 400), an invalid schedule, time zone or status (400), a missing source
        (400), a source that is not a member (403), the built-in assistant (403) and a missing source
        room (400). Any error rolls back. Routers (app/routers/routines.py) call it.
        """

    # [DRIVING-PORT]: RoutinePort.routine_for_cancel(routine_id)
    def routine_for_cancel(self, routine_id: str) -> Routine:
        """Use case: E1.3.
        Concept: the routine a cancel request names.
        Contract: returns the routine with the id, in any Workspace; it refuses a missing one (404). It opens
        no unit of work. Boundary (app/boundary/routines.py) calls it.
        """

    # [DRIVING-PORT]: RoutinePort.control_routine(caller, control)
    def control_routine(self, caller: RoutineCaller, control: CancelRoutine | QueueRoutine) -> None:
        """Use case: E1.3.
        Concept: cancelling a routine, or running it now.
        Contract: in one unit of work, cancels an active or paused routine, keeping its queue and history,
        or locks it and moves its next fire to now, and commits; a run now posts nothing, and the scheduler
        applies its usual claim and eligibility checks. A cancel decides from the routine read by
        `routine_for_cancel` and writes only within the authorized Workspace. It refuses a missing Workspace for a cancel (404), bad credentials (401), a routine of
        another Workspace or a missing one (404), a routine already cancelled (400) and running one that is
        not active (400). Any error rolls back. Routers (app/routers/routines.py) and Boundary
        (app/boundary/routines.py) call it.
        """

    # [DRIVING-PORT]: RoutinePort.list_routines(caller, status, channel)
    def list_routines(self, caller: RoutineCaller, status: str | None, channel: str | None) -> list[ListedRoutine]:
        """Use case: E1.4.
        Concept: the Workspace's routines with their latest run.
        Contract: returns the routines of the status, or every one not cancelled, of the channel when one is
        given (as the source room or the queue), soonest next fire first, each with its full agreement and
        latest run's outcome. It refuses a missing Workspace (404) and bad
        credentials (401). Routers (app/routers/routines.py) call it.
        """

    # [DRIVING-PORT]: RoutinePort.list_runs(caller, routine_id, limit)
    def list_runs(self, caller: RoutineCaller, routine_id: str, limit: int) -> list[RoutineRun]:
        """Use case: E1.5.
        Concept: a routine's recent runs and their outcomes.
        Contract: returns the routine's latest runs up to the limit, from its tagged fires across the
        Workspace, former queues included; a skip without a fire message has none. The next fire in the
        same queue closes a run's answer window; the replies are the recorded agent's, else the current
        owner's. A run is failed when all its answers are errors or carry a failure status, else responded;
        unanswered once a later fire came or 30 minutes passed, else waiting. The newest chat or error
        gives at most 2000 characters of summary. It refuses bad credentials (401) and a missing routine (404). Routers
        (app/routers/routines.py) call it.
        """

    # [DRIVING-PORT]: RoutinePort.source_room_summary(channel)
    def source_room_summary(self, channel: str) -> list[RoutineSummary]:
        """Use case: E1.6.
        Concept: the routines a room started.
        Contract: returns the routines not cancelled whose source room is the channel, oldest first, with
        their id, name, status, schedule, time zone and next and last fire times, but not their
        instructions, queue or history. It checks no credential: the guest and owner share entries check
        their link or owner first. Boundary (app/boundary/routines.py) calls it.
        """


def fallback_context(name: str, message: str, schedule: str) -> str:
    return f"Routine: {name}\n\nTask: {message}\nSchedule: {schedule}"


def run_outcome(replies: list[RoutineReply]) -> str | None:
    answers = [reply for reply in replies if (reply.message_type or "chat") in _ANSWERS]
    if not answers:
        return None
    return "failed" if all(reply.message_type == "error" or reply.status in _FAILED for reply in answers) else "ok"


def _next_fire(schedule: RoutineSchedule, tz: str | None) -> datetime:
    return compute_next_fires_at(schedule.hour, schedule.minute, schedule.days, schedule.interval_minutes, tz=tz)


class RoutineOperations:
    def __init__(self, work: UnitOfWork, routines: Routines, agents: Agents,
                 rooms: RoomStore, context: RoutineContext):
        self.work = work
        self.routines = routines
        self.agents = agents
        self.rooms = rooms
        self.context = context

    @staticmethod
    def _authorized(caller: RoutineCaller, *, missing: str | None = "Network not found") -> str:
        if caller.workspace is None and missing is not None:
            raise RoutineRejected(404, missing)
        if caller.workspace is None or not caller.allowed:
            raise RoutineRejected(401, "Invalid credentials")
        return caller.workspace

    def _require(self, routine_id: str) -> Routine:
        routine = self.routines.get(routine_id)
        if routine is None:
            raise RoutineRejected(404, "Routine not found")
        return routine

    def _require_agent(self, source: str) -> str:
        agent = source.removeprefix("openagents:")
        if not agent:
            raise RoutineRejected(400, "source is required")
        if self.agents.agent(agent) is None:
            raise RoutineRejected(403, f"source '{source}' is not a member of this workspace")
        return agent

    def _source_room(self, name: str | None, *, required: bool) -> str | None:
        room = self.rooms.room(name) if name or required else None
        valid = room is not None and room.status not in (None, "deleted") and not room.name.startswith(("routine:", "routines:"))
        if required and not valid:
            raise RoutineRejected(400, "Source conversation not found")
        return room.name if valid else None

    def _find_queue(self, agent: str) -> tuple[str, RoomDraft | None]:
        found = self.agents.agent(agent)
        if found is not None and found.builtin_assistant:
            raise PersonalRoutineAgent()
        name = f"routines:{agent}"
        if self.rooms.room(name) is not None:
            return name, None
        return name, RoomDraft(name, agent, False, "system:routine", agent, None, "public", None, False, None)

    def _stage_queue(self, queue: RoomDraft | None, agent: str) -> None:
        if queue is not None:
            room = self.rooms.create(queue)
            self.rooms.add_agent(room.id, agent)

    async def agree_routine(self, caller: RoutineCaller, agreement: CreateRoutine | EditRoutine) -> Routine:
        workspace = self._authorized(caller)
        self.work.open()
        try:
            if isinstance(agreement, CreateRoutine):
                routine = await self._create(workspace, agreement)
            else:
                routine = await self._edit(agreement)
            self.work.commit()
        except ScheduleRejected as exc:
            self.work.rollback()
            raise RoutineRejected(400, str(exc)) from exc
        except Exception:
            self.work.rollback()
            raise
        return self._require(routine.id)

    async def _create(self, workspace: str, request: CreateRoutine) -> Routine:
        schedule = validate_schedule(request.schedule)
        tz = validate_timezone(request.timezone) or "UTC"
        agent = self._require_agent(request.source)
        source_room = self._source_room(request.source_channel or request.channel, required=bool(request.source_channel))
        context = request.context or await self.context.prepare(
            request.name, request.message, describe_schedule(schedule, tz), request.conversation_history,
        )
        queue_name, queue = self._find_queue(agent)
        self.work.write()
        self._stage_queue(queue, agent)
        routine = Routine(str(uuid4()), workspace, request.name, request.message, context, schedule, agent,
                          queue_name, _next_fire(schedule, tz), source_room, request.thread_id, timezone=tz)
        self.routines.save(routine)
        return routine

    async def _edit(self, request: EditRoutine) -> Routine:
        current = self._require(request.routine_id)
        if current.status == "cancelled":
            raise RoutineRejected(400, "Routine is cancelled")
        schedule = revise_schedule(current.schedule, request.schedule, current.schedule_fields)
        tz = validate_timezone(request.timezone) or current.timezone or "UTC"
        if request.status is not None and request.status not in ("active", "paused"):
            raise RoutineRejected(400, "status must be 'active' or 'paused' (use DELETE to cancel)")
        agent = self._require_agent(request.source) if request.source is not None else current.created_by
        source_room = (self._source_room(request.source_channel, required=True)
                       if request.source_channel is not None else current.source_channel_name)
        if current.schedule is None or schedule is None:
            raise TypeError("A daily schedule requires an hour and minute")
        previous_fallback = fallback_context(current.name, current.message,
                                             describe_schedule(current.schedule, current.timezone))
        name = (request.name or "").strip() or current.name
        message = (request.message or "").strip() or current.message
        queue_name, queue = self._find_queue(agent) if agent != current.created_by else (current.channel_name, None)
        schedule_changed = schedule is not current.schedule
        # The same hour on another clock is another time.
        clock_changed = tz != (current.timezone or "UTC") and not isinstance(schedule, IntervalSchedule)
        regenerate = request.context is None and message != current.message
        edited_task = replace(current, name=name, message=message, source_channel_name=source_room)
        assigned_source = ("source_channel_name",) if request.source_channel is not None else ()
        previous = current
        if queue is not None:
            self.work.write()
            self.routines.save(edited_task, previous=current, supplied=assigned_source)
            # Creating the queue flushes the new room and the routine's task/source edits.
            self._stage_queue(queue, agent)
            previous = edited_task
            assigned_source = ()
        context = await self._edit_context(current, request, name, message, schedule, tz,
                                           previous_fallback, regenerate)
        resumed = request.status == "active" and current.status != "active"
        self.work.write()
        edited = replace(edited_task, context=context, schedule=schedule,
                         stored_schedule=None if schedule_changed else current.stored_schedule,
                         created_by=agent, channel_name=queue_name,
                         status=request.status or current.status, timezone=tz,
                         next_fires_at=(_next_fire(schedule, tz) if schedule_changed or clock_changed or resumed
                                        else current.next_fires_at))
        supplied = assigned_source + tuple(field for field in ("context", "status") if getattr(request, field) is not None)
        self.routines.save(edited, previous=previous, supplied=supplied)
        return edited

    async def _edit_context(self, current: Routine, request: EditRoutine, name: str, message: str,
                            schedule: RoutineSchedule, tz: str, previous_fallback: str,
                            regenerate: bool) -> str | None:
        schedule_text = describe_schedule(schedule, tz)
        if request.context is not None:
            return request.context
        if regenerate:
            return await self.context.prepare(name, message, schedule_text, request.conversation_history)
        moved = schedule is not current.schedule or tz != (current.timezone or "UTC")
        if (name != current.name or moved) and current.context == previous_fallback:
            return fallback_context(name, message, schedule_text)
        return current.context

    def routine_for_cancel(self, routine_id: str) -> Routine:
        routine = self.routines.for_cancel(routine_id)
        if routine is None:
            raise RoutineRejected(404, "Routine not found")
        return routine

    def control_routine(self, caller: RoutineCaller, control: CancelRoutine | QueueRoutine) -> None:
        cancel = isinstance(control, CancelRoutine)
        workspace = self._authorized(caller, missing="Workspace not found" if cancel else None)
        self.work.open()
        try:
            if cancel:
                current = control.routine
                if current.workspace != workspace:
                    raise RoutineRejected(404, "Routine not found")
                if current.status == "cancelled":
                    raise RoutineRejected(400, "Routine is already cancelled")
                changed = replace(current, status="cancelled")
            else:
                current = self.routines.lock_for_run(control.routine_id)
                if current is None:
                    raise RoutineRejected(404, "Routine not found")
                if current.status != "active":
                    raise RoutineRejected(400, "Resume the routine before running it")
                changed = replace(current, next_fires_at=datetime.now(timezone.utc))
            self.work.write()
            self.routines.save(changed, previous=current)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise

    def list_routines(self, caller: RoutineCaller, status: str | None, channel: str | None) -> list[ListedRoutine]:
        self._authorized(caller)
        return [ListedRoutine(routine, next(iter(self._runs(routine, 1)), None))
                for routine in self.routines.list(status, channel)]

    def list_runs(self, caller: RoutineCaller, routine_id: str, limit: int) -> list[RoutineRun]:
        self._authorized(caller, missing=None)
        return self._runs(self._require(routine_id), limit)

    def _runs(self, routine: Routine, limit: int) -> list[RoutineRun]:
        runs = []
        for fire in self.routines.runs(routine, limit):
            outcome = run_outcome(fire.replies)
            if outcome is not None:
                status = "failed" if outcome == "failed" else "responded"
            else:
                stale = int(datetime.now(timezone.utc).timestamp() * 1000) - fire.timestamp >= ROUTINE_STUCK_MS
                status = "unanswered" if fire.next_fire or stale else "waiting"
            summary = next((reply.content[:2000] for reply in fire.replies if reply.message_type in _ANSWERS), None)
            runs.append(RoutineRun(fire.id, fire.timestamp, status, summary, fire.channel_name))
        return runs

    def source_room_summary(self, channel: str) -> list[RoutineSummary]:
        return [RoutineSummary(row.id, row.name, row.status, row.schedule_fields, row.timezone,
                               row.next_fires_at, row.last_fired_at)
                for row in self.routines.for_source_room(channel)]
