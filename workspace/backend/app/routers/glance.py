"""GET /v1/glance: what matters now in the caller's rooms (services/glance.py, Pixel Team #93)."""
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header
from sqlalchemy.orm import Session

from app.database import get_db
from app.response import ResponseCode, json_response, success_response
from app.routers.sharing import _load
from app.services import glance

router = APIRouter(prefix="/v1/glance", tags=["Glance"])


@router.get("")
def get_glance(
    network: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    ctx, err = _load(db, network, x_workspace_token, authorization)
    if err:
        return err
    if not ctx.viewer.is_human or not ctx.viewer.email or ctx.role not in ("member", "admin", "owner"):
        return json_response(ResponseCode.FORBIDDEN, "Sign in as a workspace member")
    if not glance.enabled_for(ctx.viewer.email):
        return success_response({"enabled": False, "items": [], "made_at": None, "refreshing": False})
    shown, make = glance.read(db, str(ctx.wid), ctx.viewer)
    if make:
        background_tasks.add_task(glance.make, str(ctx.wid), ctx.viewer)
    return success_response(shown)
