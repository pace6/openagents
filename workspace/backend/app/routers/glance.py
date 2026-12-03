"""What matters now in the caller's rooms (services/glance.py, Pixel Team #93).

GET /v1/glance?network=          what the card shows, and who picks it
GET /v1/glance/choices?network=  the caller's own bots, and which of them can pick
PUT /v1/glance/by {network, by}  "workspace" | "off" | "bot:<agent name>"
PUT /v1/glance/over {network, message_id, over}  a thing the caller sees is over, or is not after all
"""
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.response import ResponseCode, json_response, success_response
from app.routers.sharing import _load
from app.services import glance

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
    wid, email = str(ctx.wid), ctx.viewer.email
    return success_response({"enabled": glance.enabled(), "by": glance.chosen(db, wid, email),
                             "bots": glance.own_bots(db, wid, email)})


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
    if not glance.choose(db, str(ctx.wid), ctx.viewer.email, body.by):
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
    if not glance.put_away(db, str(ctx.wid), ctx.viewer.email, body.message_id, body.over):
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
    if not glance.enabled():
        return success_response({"enabled": False, "items": [], "made_at": None, "refreshing": False})
    shown, by = glance.read(db, str(ctx.wid), ctx.viewer)
    if by:
        background_tasks.add_task(glance.make, str(ctx.wid), ctx.viewer, by)
    return success_response(shown)
