"""What matters now in the caller's rooms (Pixel Team #93).

GET /v1/glance?network=          what the card shows, and who picks it
GET /v1/glance/choices?network=  the caller's own bots, and which of them can pick
PUT /v1/glance/by {network, by}  "workspace" | "off" | "bot:<agent name>"
PUT /v1/glance/over {network, message_id, over}  a thing the caller sees is over, or is not after all
"""
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.boundary.glance import glance_for, refresh_glance
from app.database import get_db
from app.response import ResponseCode, json_response, success_response
from app.routers.sharing import _load

router = APIRouter(prefix="/v1/glance", tags=["Glance"])


class ByInput(BaseModel):
    network: str
    by: str = Field(max_length=200)


class OverInput(BaseModel):
    network: str
    message_id: str = Field(max_length=200)
    over: bool = True


def _member(db, network, token, authorization):
    ctx, err = _load(db, network, token, authorization)
    if err:
        return None, err
    if not ctx.viewer.is_human or not ctx.viewer.email or ctx.role not in ("member", "admin", "owner"):
        return None, json_response(ResponseCode.FORBIDDEN, "Sign in as a workspace member")
    return ctx, None


@router.get("/choices")
def get_choices(
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    ctx, err = _member(db, network, x_workspace_token, authorization)
    if err:
        return err
    with glance_for(db, str(ctx.wid)) as glance:
        return success_response(glance.choices(ctx.viewer))


@router.put("/by")
def put_by(
    body: ByInput,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    ctx, err = _member(db, body.network, x_workspace_token, authorization)
    if err:
        return err
    with glance_for(db, str(ctx.wid)) as glance:
        if not glance.choose(ctx.viewer, body.by):
            return json_response(ResponseCode.BAD_REQUEST, "Choose workspace, off, or a bot of your own that can answer")
    return success_response({"by": body.by})


@router.put("/over")
def put_over(
    body: OverInput,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    ctx, err = _member(db, body.network, x_workspace_token, authorization)
    if err:
        return err
    workspace_id = str(ctx.wid)
    with glance_for(db, workspace_id) as glance:
        if not glance.put_away(workspace_id, ctx.viewer, body.message_id, body.over):
            return json_response(ResponseCode.NOT_FOUND, "That is not on your card")
    return success_response({"message_id": body.message_id, "over": body.over})


@router.get("")
def get_glance(
    network: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    ctx, err = _member(db, network, x_workspace_token, authorization)
    if err:
        return err
    workspace_id = str(ctx.wid)
    with glance_for(db, workspace_id) as glance:
        result = glance.read(workspace_id, ctx.viewer)
    if result.claimed_picker:
        background_tasks.add_task(refresh_glance, workspace_id, ctx.viewer, result.claimed_picker)
    return success_response(result.card)
