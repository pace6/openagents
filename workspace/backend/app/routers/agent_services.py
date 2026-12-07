"""Reusable services have audiences independent of their backing agents."""
import uuid
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic_core import PydanticCustomError
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import Channel
from app.response import json_response, success_response
from app.routers.sharing import _load, _after_message_hooks
from app.services.message_staging import try_stage_message_blocking
from app.boundary.room_lifecycle import stage_trusted_room
from app.boundary.sharing import service_agreements, starter_access
from app.business.services import ServiceAgreement
from app.business.sharing import StartRefused
from openagents.core.onm_events import Event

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
    return success_response(serialize(service, ctx.viewer.email))


def serialize(service, email):
    result = {key: getattr(service, key) for key in ('id','agent_name','owner_email','name','description','example_requests','required_inputs','request_approver_email')}
    result['can_manage'] = service.owner_email == email
    if result['can_manage']:
        result['instructions'] = service.instructions
    return result

@router.get("")
def list_services(network: str, db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, err = _load(db, network, x_workspace_token, authorization)
    if err: return err
    with service_agreements(db, ctx.wid, ctx.viewer) as services:
        return success_response([serialize(service, ctx.viewer.email) for service in services.list_services(ctx.wid)])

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
            service, content = access.authorize_service_start(ctx.wid, ctx.viewer.email, sid, body.content)
        except StartRefused as exc:
            if exc.detail:
                raise HTTPException(exc.status, str(exc)) from exc
            return json_response(exc.status, str(exc))
    name, email = f"service-{uuid.uuid4().hex[:12]}", ctx.viewer.email
    source = f"human:{email}"
    created = stage_trusted_room(db, ctx.workspace, token=ctx.workspace.password_hash, source=source, creation={
        "name": name, "title": service.name, "visibility": "private", "owner_email": email,
        "creator_email": email, "human_participants": [email], "participants": [service.agent_name], "director_email": email,
    }, metadata={"sender_email": email})
    if created is None:
        raise HTTPException(502, "Could not create the request")
    db.commit()
    channel = db.execute(select(Channel).where(Channel.workspace_id == ctx.wid, Channel.name == name)).scalar_one()
    channel.service_id = service.id
    db.commit()
    notices = []
    posted = try_stage_message_blocking(Event(type="workspace.message.posted", source=source, target=f"channel/{name}",
        payload={"content": f"@{service.agent_name} {content}", "sender_email": email, "message_type": "chat"},
        metadata={"sender_email": email}), ctx.workspace, db, token=ctx.workspace.password_hash, notices=notices)
    if posted is None:
        raise HTTPException(502, "Request created but could not be delivered")
    db.commit()
    _after_message_hooks(background_tasks, ctx.wid, posted, notices)
    return success_response({"channel": name, "title": service.name})
