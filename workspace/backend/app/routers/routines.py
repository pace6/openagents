"""REST for recurring scheduled tasks."""

from fastapi import APIRouter, Depends, Header, Path, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.boundary.routines import cancel_routine_request, routine_payload, routine_refusal, routine_request, run_payload
from app.business.routine_schedule import RoutineScheduleInput
from app.business.routines import CreateRoutine, EditRoutine, QueueRoutine, RoutineRejected
from app.database import get_db
from app.response import success_response


router = APIRouter(prefix="/v1", tags=["Routines"])


class CreateRoutineRequest(BaseModel):
    name: str
    message: str
    context: str | None = None
    conversation_history: str | None = None
    hour: int | None = None
    minute: int | None = None
    days: list[int] | None = None
    interval_minutes: int | None = None
    network: str
    source: str
    channel: str | None = None
    thread_id: str | None = None
    source_channel: str | None = None
    # IANA name of the clock hour and minute are on (Asia/Bangkok); UTC when left out.
    timezone: str | None = None


class UpdateRoutineRequest(BaseModel):
    """Partial edit of an existing routine — every field is optional.

    Schedule edits follow the same either/or rule as creation: send
    `interval_minutes` for interval mode, or `hour`/`minute`/`days` for daily
    mode. Fields left out keep their current value, so a daily routine can
    change just its `days` without repeating the time.
    """

    network: str
    name: str | None = None
    message: str | None = None
    context: str | None = None
    conversation_history: str | None = None
    hour: int | None = None
    minute: int | None = None
    days: list[int] | None = None
    interval_minutes: int | None = None
    source: str | None = None
    source_channel: str | None = None
    status: str | None = None
    timezone: str | None = None


def _schedule(body: CreateRoutineRequest | UpdateRoutineRequest) -> RoutineScheduleInput:
    return RoutineScheduleInput(body.hour, body.minute, body.days, body.interval_minutes)


@router.post("/routines")
async def create_routine(
    body: CreateRoutineRequest, db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None), authorization: str | None = Header(None),
):
    """Create a recurring scheduled routine."""
    agreement = CreateRoutine(body.name, body.message, body.source, _schedule(body),
                              body.context, body.conversation_history, body.source_channel,
                              body.channel, body.thread_id, body.timezone)
    try:
        with routine_request(db, body.network, x_workspace_token, authorization) as (operations, caller):
            routine = await operations.agree_routine(caller, agreement)
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response(routine_payload(routine))


@router.get("/routines")
def list_routines(
    network: str = Query(...), channel: str | None = Query(None), status: str | None = Query(None),
    db: Session = Depends(get_db), x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    """List routines in scope (active + paused unless `status` narrows it)."""
    try:
        with routine_request(db, network, x_workspace_token, authorization) as (operations, caller):
            routines = operations.list_routines(caller, status, channel)
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response({"routines": [
        {**routine_payload(item.routine), "latest_run": run_payload(item.latest_run)} for item in routines
    ]})


@router.patch("/routines/{routine_id}")
async def update_routine(
    body: UpdateRoutineRequest, routine_id: str = Path(...), db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None), authorization: str | None = Header(None),
):
    """Edit a routine in place.

    Everything a routine was created with can be changed — the task, the
    schedule, the owning agent — plus `status` for pause/resume. Editing
    used to mean cancel-and-recreate, which minted a new id and dropped the
    `last_fired_at` history along with it.
    """
    agreement = EditRoutine(routine_id, _schedule(body), body.name, body.message, body.context,
                            body.conversation_history, body.source, body.source_channel, body.status,
                            body.timezone)
    try:
        with routine_request(db, body.network, x_workspace_token, authorization) as (operations, caller):
            routine = await operations.agree_routine(caller, agreement)
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response(routine_payload(routine))


@router.delete("/routines/{routine_id}")
def cancel_routine(
    routine_id: str = Path(...), network: str | None = Query(None), db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None), authorization: str | None = Header(None),
):
    """Cancel a routine, active or paused."""
    try:
        cancel_routine_request(db, routine_id, x_workspace_token, authorization)
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response({"id": routine_id, "status": "cancelled"})


@router.get("/routines/{routine_id}/runs")
def list_routine_runs(
    routine_id: str, network: str = Query(...), limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db), x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    try:
        with routine_request(db, network, x_workspace_token, authorization) as (operations, caller):
            runs = operations.list_runs(caller, routine_id, limit)
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response({"runs": [run_payload(run) for run in runs]})


@router.post("/routines/{routine_id}/run")
def run_routine_now(
    routine_id: str, network: str = Query(...), db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None), authorization: str | None = Header(None),
):
    try:
        with routine_request(db, network, x_workspace_token, authorization) as (operations, caller):
            operations.control_routine(caller, QueueRoutine(routine_id))
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response({"status": "queued"})
