"""GET /v1/shared-in-chat: pictures and web pages of one chat (services/shared_in_chat.py, Pixel Team #101)."""
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Channel
from app.response import ResponseCode, json_response, success_response
from app.routers.sharing import _load
from app.services import shared_in_chat
from app.services.access_model import can_view_channel

router = APIRouter(prefix="/v1/shared-in-chat", tags=["Shared in chat"])


def _peer(person: Optional[str]) -> str:
    """A person by their address in lower case; a bot (openagents:<name>) as it is named."""
    p = (person or "").strip()
    return p if p.startswith("openagents:") else p.lower()


@router.get("")
def get_shared(
    request: Request,
    network: str,
    kind: str,
    channel: Optional[str] = None,
    person: Optional[str] = None,
    before: Optional[str] = Query(None, pattern=r"^\d{1,16}:.{1,200}$"),
    limit: int = Query(60, ge=1, le=200),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    ctx, err = _load(db, network, x_workspace_token, authorization)
    if err:
        return err
    if not ctx.viewer.is_human or not ctx.viewer.email:
        return json_response(ResponseCode.FORBIDDEN, "Sign in to see what was sent here")
    if kind not in shared_in_chat.KINDS or bool(channel) == bool(person):
        return json_response(ResponseCode.BAD_REQUEST, "Give kind (picture, media or web) and one of channel and person")
    if channel:
        room = db.execute(select(Channel).where(
            Channel.workspace_id == ctx.wid, Channel.name == channel, Channel.status != "deleted")).scalar_one_or_none()
        if room is None or not can_view_channel(db, ctx.wid, ctx.viewer, room):
            return json_response(ResponseCode.NOT_FOUND, "Thread not found")
    return success_response(shared_in_chat.list_shared(
        db, str(ctx.wid), kind, room=channel, me=ctx.viewer.email, person=_peer(person),
        before=(int(before.split(":", 1)[0]), before.split(":", 1)[1]) if before else None, limit=limit,
        viewer=ctx.viewer, host=request.url.netloc))
