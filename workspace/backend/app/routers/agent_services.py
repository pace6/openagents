"""Reusable services have audiences independent of their backing agents."""
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic_core import PydanticCustomError
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session
from app.database import get_db
from app.response import json_response, success_response
from app.routers.sharing import _load, _after_message_hooks
from app.boundary.sharing import service_agreements, starter_access
from app.business.services import ServiceAgreement
from app.business.sharing import StartRefused

router = APIRouter(prefix="/v1/services", tags=["Services"])

class ServiceInput(BaseModel):
    agent_name: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=4000)
    instructions: str = Field(default="", max_length=30000)
    example_requests: list[str] = Field(default_factory=list, max_length=10)
    required_inputs: Optional[str] = Field(default=None, max_length=2000)
    request_approver_email: Optional[str] = None

    @field_validator("name")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise PydanticCustomError("name_required", "Name is required")
        return value.strip()

class RequestInput(BaseModel):
    content: str = Field(min_length=1, max_length=30000)


def _agree(db, ctx, body, key=None):
    with service_agreements(db, ctx.wid, ctx.viewer) as services:
        try:
            service = services.agree_service(ctx.wid, ctx.viewer.email, ServiceAgreement(**body.model_dump()), key)
        except StartRefused as exc:
            raise HTTPException(exc.status, str(exc)) from exc
    return success_response(service)

@router.get("")
def list_services(network: str, db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, err = _load(db, network, x_workspace_token, authorization)
    if err: return err
    with service_agreements(db, ctx.wid, ctx.viewer) as services:
        return success_response(services.list_services(ctx.wid, ctx.viewer.email))

@router.post("")
def create_service(body: ServiceInput, network: str, db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, err = _load(db, network, x_workspace_token, authorization)
    if err: return err
    return _agree(db, ctx, body)

@router.patch("/{sid}")
def update_service(sid: str, body: ServiceInput, network: str, db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, err = _load(db, network, x_workspace_token, authorization)
    if err: return err
    return _agree(db, ctx, body, sid)

@router.post("/{sid}/requests")
def start_service_request(sid: str, body: RequestInput, network: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db, scope="function"), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, err = _load(db, network, x_workspace_token, authorization)
    if err: return err
    with starter_access(db, ctx.wid, ctx.viewer) as access:
        try:
            started = access.start_service_request(ctx.wid, ctx.viewer, sid, body.content)
        except StartRefused as exc:
            if exc.detail:
                raise HTTPException(exc.status, str(exc)) from exc
            return json_response(exc.status, str(exc))
    _after_message_hooks(background_tasks, ctx.wid, started.posted.message, list(started.posted.notices))
    return success_response({"channel": started.room, "title": started.title})
