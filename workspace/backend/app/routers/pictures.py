"""Uploaded pictures for rooms, people and bots (services/pictures.py, Pixel Team #31)."""
import base64
import binascii
import re
from typing import Optional

from fastapi import APIRouter, Depends, Header
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.response import ResponseCode, json_response, success_response
from app.routers.sharing import _load
from app.services import pictures

router = APIRouter(prefix="/v1/pictures", tags=["Pictures"])

_DATA_URL = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,(.+)$", re.S)


class PictureUpload(BaseModel):
    # A data:image/...;base64,... URL, as /v1/account/profile takes a photo.
    data: str = Field(max_length=pictures.MAX_UPLOAD * 4 // 3 + 128)


@router.post("")
def upload_picture(
    body: PictureUpload,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    ctx, err = _load(db, network, x_workspace_token, authorization)
    if err:
        return err
    if not ctx.viewer.is_human or not ctx.viewer.email or ctx.role not in ("member", "admin", "owner"):
        return json_response(ResponseCode.FORBIDDEN, "Sign in as a workspace member to upload a picture")
    m = _DATA_URL.match(body.data.strip())
    if not m:
        return json_response(ResponseCode.BAD_REQUEST, "Send the picture as a data:image/...;base64,... URL")
    try:
        data = base64.b64decode(m.group(1), validate=True)
    except (binascii.Error, ValueError):
        return json_response(ResponseCode.BAD_REQUEST, "The picture's base64 does not decode")
    try:
        url = pictures.save(db, ctx.wid, f"human:{ctx.viewer.email}", data)
    except pictures.PictureError as exc:
        return json_response(ResponseCode.BAD_REQUEST, str(exc), status_code=exc.status)
    return success_response({"url": url})


@router.get("/{name}")
def get_picture(name: str, db: Session = Depends(get_db)):
    # No sign-in: the id is 128 random bits, and what it shows is a room's,
    # a person's or a bot's picture, as a Google profile photo URL is.
    data = pictures.read(db, name)
    if data is None:
        return Response(status_code=404)
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})
