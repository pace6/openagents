"""Routine agreement, control and readback through module-owned ports."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from app.business.access import WorkspaceCredentials, WorkspaceRef, WorkspaceRequestAccess
from app.business.conversations import UnitOfWork
from app.business.room_names import PERSONAL_ONLY
from app.business.rooms import RoomDraft, Rooms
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
    def authorize_request(self, workspace: WorkspaceRef | None, credentials: WorkspaceCredentials) -> RoutineCaller: ...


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
class SourceRoom:
    name: str
    status: str | None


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
    def get(self, routine_id: str) -> Routine | None: ...
    def for_cancel(self, routine_id: str) -> Routine | None: ...
    def lock_for_run(self, routine_id: str) -> Routine | None: ...
    def save(self, routine: Routine, *, previous: Routine | None = None,
             supplied: tuple[str, ...] = ()) -> None: ...
    def list(self, status: str | None, channel: str | None) -> list[Routine]: ...
    def for_source_room(self, channel: str) -> list[Routine]: ...
    def runs(self, routine: Routine, limit: int) -> list[RoutineFire]: ...
    def due(self, now: datetime) -> list[Routine]: ...
    def claim_due(self, routine_id: str, now: datetime, next_fire: datetime) -> bool: ...
    def latest_fire(self, workspace: str, room: str) -> int | None: ...
    def answered(self, workspace: str, room: str, agent: str, after: int) -> bool: ...
    def recent_runs(self, workspace: str, room: str, agent: str) -> QueueHistory: ...
    def stamp_fire(self, routine_id: str, when: datetime) -> None: ...


class RoutineAccess(Protocol):
    def agent(self, name: str) -> bool: ...
    def personal_agent(self, name: str) -> bool: ...
    def source_room(self, name: str) -> SourceRoom | None: ...


class RoutineContext(Protocol):
    async def prepare(self, name: str, message: str, schedule: str, history: str | None) -> str: ...


class RoutinePort(Protocol):
    async def agree_routine(self, caller: RoutineCaller, agreement: CreateRoutine | EditRoutine) -> Routine: ...
    def routine_for_cancel(self, routine_id: str) -> Routine: ...
    def control_routine(self, caller: RoutineCaller, control: CancelRoutine | QueueRoutine) -> None: ...
    def list_routines(self, caller: RoutineCaller, status: str | None, channel: str | None) -> list[ListedRoutine]: ...
    def list_runs(self, caller: RoutineCaller, routine_id: str, limit: int) -> list[RoutineRun]: ...
    def source_room_summary(self, channel: str) -> list[RoutineSummary]: ...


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
    def __init__(self, work: UnitOfWork, routines: Routines, access: RoutineAccess,
                 rooms: Rooms, context: RoutineContext):
        self.work = work
        self.routines = routines
        self.access = access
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
        if not self.access.agent(agent):
            raise RoutineRejected(403, f"source '{source}' is not a member of this workspace")
        return agent

    def _source_room(self, name: str | None, *, required: bool) -> str | None:
        room = self.access.source_room(name) if name or required else None
        valid = room is not None and room.status not in (None, "deleted") and not room.name.startswith(("routine:", "routines:"))
        if required and not valid:
            raise RoutineRejected(400, "Source conversation not found")
        return room.name if valid else None

    def _find_queue(self, agent: str) -> tuple[str, RoomDraft | None]:
        if self.access.personal_agent(agent):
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
