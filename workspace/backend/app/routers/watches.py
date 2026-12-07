"""Workspace endpoints for watches on threads and agents."""

from fastapi import APIRouter, Depends, Header, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.boundary.watches import watch_payload, watch_request
from app.business.watches import MonitorRequest, WatchRejected
from app.database import get_db
from app.response import json_response, success_response


router = APIRouter(prefix="/v1", tags=["Watches"])


class CreateWatchRequest(BaseModel):
    network: str
    source: str
    channel: str
    subject_kind: str = Field(pattern=r"^(thread|agent)$")
    subject: str = Field(min_length=1)
    note: str | None = None
    minutes: int | None = None
    max_fires: int | None = None


@router.post("/watches")
def create_watch(
    body: CreateWatchRequest,
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    request = MonitorRequest(**body.model_dump(exclude={"network"}))
    with watch_request(db, body.network, x_workspace_token, authorization,
                       agent=request.watcher, identify=bool(request.watcher and request.origin)) as (operations, caller):
        try:
            watch, refreshed = operations.monitor(caller, request)
        except WatchRejected as exc:
            return json_response(exc.status, str(exc))
    return success_response({"watch": watch_payload(watch), "refreshed": refreshed})


@router.get("/watches")
def list_watches(
    network: str = Query(...),
    source: str | None = Query(None),
    channel: str | None = Query(None),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    with watch_request(db, network, x_workspace_token, authorization) as (operations, caller):
        try:
            rows = operations.list_watches(caller, source, channel)
        except WatchRejected as exc:
            return json_response(exc.status, str(exc))
    return success_response({"watches": [watch_payload(watch) for watch in rows]})


@router.delete("/watches/{watch_id}")
def stop_watch(
    watch_id: str = Path(...),
    network: str | None = Query(None),
    db: Session = Depends(get_db),
    x_workspace_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    with watch_request(db, watch_id, x_workspace_token, authorization, stop=True) as (operations, caller):
        try:
            operations.stop_watch(caller, watch_id)
        except WatchRejected as exc:
            return json_response(exc.status, str(exc))
    return success_response({"id": watch_id, "status": "stopped"})
