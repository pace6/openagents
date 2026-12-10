"""Resolve Routine callers and translate agreement and run data for the wire."""

from contextlib import contextmanager
from dataclasses import asdict
from datetime import timezone

from fastapi import HTTPException

from app.business.access import WorkspaceCredentials
from app.business.routines import CancelRoutine, PersonalRoutineAgent, Routine, RoutineCaller, RoutinePort, RoutineRequestPort
from app.business.scheduling import Timer, TimerPort
from app.response import json_response
from app.services.workspace_directory import resolve_workspace


_operations: RoutinePort
_timers: TimerPort
_request_access: RoutineRequestPort


def bind_routines(operations: RoutinePort, open_scope, request_access: RoutineRequestPort):
    global _operations, _open_scope, _request_access
    _operations, _open_scope, _request_access = operations, open_scope, request_access


def bind_timers(timers: TimerPort) -> None:
    global _timers
    _timers = timers


def _caller(workspace, token, authorization) -> RoutineCaller:
    """The caller of a routine or timer request, by Sharing/Access's credential rule: the shared Workspace
    credential, a Workspace-wide connection credential, a recognized role in the Workspace, or no
    credential when sign-in is optional and the shared credential is empty. A bearer that does not repeat
    the machine credential takes precedence over machine access; one that repeats it is checked as the
    machine credential. It refuses a deleted Workspace, an invalid sign-in and a room-scoped credential
    alone; the operation then answers 401. Create, edit and list answer 404 for a missing Workspace;
    history and run now answer 401. A cancel reads the routine or timer first, ignores the Workspace the
    request names, and answers 404 when it or its Workspace is missing.
    """
    return _request_access.authorize_request(workspace, WorkspaceCredentials(token, authorization))


@contextmanager
def routine_request(db, network, token, authorization):
    caller = _caller(resolve_workspace(db, network), token, authorization)
    with _open_scope(db, caller.workspace):
        yield _operations, caller


def cancel_routine_request(db, routine_id, token, authorization) -> None:
    with _open_scope(db, None) as scope:
        routine = _operations.routine_for_cancel(routine_id)
        workspace = scope.workspace(routine.workspace)
    caller = _caller(workspace, token, authorization)
    with _open_scope(db, caller.workspace):
        _operations.control_routine(caller, CancelRoutine(routine))


@contextmanager
def timer_request(db, network, token, authorization):
    caller = _caller(resolve_workspace(db, network), token, authorization)
    with _open_scope(db, caller.workspace):
        yield _timers, caller


def cancel_timer_request(db, timer_id, token, authorization) -> None:
    with _open_scope(db, None) as scope:
        target = _timers.timer_for_cancel(timer_id)
        workspace = scope.workspace(target.workspace)
        _timers.cancel_timer(_caller(workspace, token, authorization), target)


def routine_refusal(exc):
    if isinstance(exc, PersonalRoutineAgent):
        raise HTTPException(exc.status, str(exc)) from exc
    return json_response(exc.status, str(exc))


def _iso(value):
    return value.isoformat() if value is not None else None


def routine_payload(routine: Routine) -> dict:
    schedule = routine.schedule_fields
    return {
        "id": routine.id, "name": routine.name, "message": routine.message, "context": routine.context,
        "schedule_hour": schedule.hour, "schedule_minute": schedule.minute,
        "schedule_days": schedule.days, "schedule_interval_minutes": schedule.interval_minutes,
        "timezone": routine.timezone, "next_fires_at": _iso(routine.next_fires_at),
        "last_fired_at": _iso(routine.last_fired_at), "status": routine.status, "created_by": routine.created_by,
        "channel_name": routine.channel_name, "thread_id": routine.thread_id,
        "source_channel_name": routine.source_channel_name, "created_at": _iso(routine.created_at),
    }


def timer_payload(timer: Timer) -> dict:
    return {
        "id": timer.id, "message": timer.message, "delay_seconds": timer.delay, "fires_at": _iso(timer.fires_at),
        "status": timer.status, "created_by": timer.creator, "channel_name": timer.channel, "thread_id": timer.thread_id,
        "created_at": _iso(timer.created_at),
    }


def run_payload(run):
    return asdict(run) if run is not None else None


def _share_iso(value):
    if value is not None and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return _iso(value)


def shared_routine_summaries(db, workspace_id, channel) -> list[dict]:
    with _open_scope(db, workspace_id):
        rows = _operations.source_room_summary(channel)
    return [{
        "id": row.id, "name": row.name, "status": row.status,
        "scheduleHour": row.schedule.hour, "scheduleMinute": row.schedule.minute,
        "scheduleDays": row.schedule.days, "scheduleIntervalMinutes": row.schedule.interval_minutes,
        "timezone": row.timezone, "nextFiresAt": _share_iso(row.next_fires_at),
        "lastFiredAt": _share_iso(row.last_fired_at),
    } for row in rows]
