"""REST for one-shot timers."""

from fastapi import APIRouter, Depends, Header, Path, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.boundary.routines import cancel_timer_request, routine_refusal, timer_payload, timer_request
from app.business.routines import RoutineRejected
from app.business.scheduling import TimerRequest
from app.database import get_db
from app.response import success_response


router = APIRouter(prefix="/v1", tags=["Timers"])


class CreateTimerRequest(BaseModel):
    delay: int
    message: str
    network: str
    source: str
    channel: str | None = None
    thread_id: str | None = None


@router.post("/timers")
def create_timer(
    body: CreateTimerRequest, db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None), authorization: str | None = Header(None),
):
    """Create a timer that posts a message to the channel after a delay."""
    request = TimerRequest(body.delay, body.message, body.source, body.channel, body.thread_id)
    try:
        with timer_request(db, body.network, x_workspace_token, authorization) as (operations, caller):
            timer = operations.set_timer(caller, request)
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response(timer_payload(timer))


@router.get("/timers")
def list_timers(
    network: str = Query(...), channel: str | None = Query(None), db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None), authorization: str | None = Header(None),
):
    """List active timers in scope."""
    try:
        with timer_request(db, network, x_workspace_token, authorization) as (operations, caller):
            timers = operations.list_timers(caller, channel)
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response({"timers": [timer_payload(timer) for timer in timers]})


@router.delete("/timers/{timer_id}")
def cancel_timer(
    timer_id: str = Path(...), network: str | None = Query(None), db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None), authorization: str | None = Header(None),
):
    """Cancel an active timer."""
    try:
        cancel_timer_request(db, timer_id, x_workspace_token, authorization)
    except RoutineRejected as exc:
        return routine_refusal(exc)
    return success_response({"id": timer_id, "status": "cancelled"})
