# -*- coding: utf-8 -*-
"""
Pictures for rooms, people and bots (Pixel Team #31).

A picture is one string, drawn the same way by the web and Pixel Team:

- "waves:<seed>": a room's DiceBear Waves from <seed>
- "beam:<seed>": a person's or a bot's boring-avatars beam from <seed>
- an uploaded picture's URL, "https://<host>/v1/pictures/<id>.jpg"
- None: the default (waves from the room's name, beam from the email or the
  agent's name)

An upload (POST /v1/pictures) is cropped to its centre square, made 256 x
256, written as a JPEG without its metadata, and served without sign-in by
its unguessable id, the way Google serves profile photos: lists of rooms and
bots then carry a short URL, never the picture itself. Only a URL of a
picture uploaded here is taken as a room's, a person's or a bot's picture,
so none can point at somebody else's server.
"""

import io
import re
import uuid
from typing import Optional

from sqlalchemy import select

SIDE = 256
MAX_UPLOAD = 3 * 1024 * 1024
_SEED = r"[^\s]{1,64}"
WAVES = re.compile(rf"^waves:{_SEED}$")
BEAM = re.compile(rf"^beam:{_SEED}$")
_URL = re.compile(r"^https://[^/\s]+/v1/pictures/([0-9a-f]{32})\.jpg$")
ID = re.compile(r"^([0-9a-f]{32})\.jpg$")


class PictureError(ValueError):
    """Why an upload was not taken, for the person."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def picture_id(value: str) -> Optional[str]:
    m = _URL.match(value or "")
    return m.group(1) if m else None


def is_ours(db, value: str, workspace_id: Optional[str] = None) -> bool:
    """True when ``value`` is the URL of a picture uploaded here (in that workspace, when given)."""
    from app.models import Picture
    pid = picture_id(value)
    if pid is None:
        return False
    query = select(Picture.id).where(Picture.id == pid)
    if workspace_id is not None:
        query = query.where(Picture.workspace_id == str(workspace_id))
    return db.execute(query).first() is not None


def face_ok(db, value: str) -> bool:
    """A person's or a bot's picture: beam from a seed, or one uploaded here."""
    return bool(BEAM.match(value)) or is_ours(db, value)


def url_for(picture_id_: str) -> str:
    from app.config import config
    return f"{config.PUBLIC_API_BASE.rstrip('/')}/v1/pictures/{picture_id_}.jpg"


def square_jpeg(data: bytes) -> bytes:
    """The centre square of an image, SIDE px, as a JPEG with no metadata."""
    if not data:
        raise PictureError("The picture is empty.")
    if len(data) > MAX_UPLOAD:
        raise PictureError(f"The picture is larger than {MAX_UPLOAD // (1024 * 1024)} MB.", 413)
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                flat = Image.new("RGB", im.size, (255, 255, 255))
                flat.paste(im, mask=im.split()[-1])
                im = flat
            else:
                im = im.convert("RGB")
            im = ImageOps.fit(im, (SIDE, SIDE), method=Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, "JPEG", quality=85, optimize=True)
            return out.getvalue()
    except PictureError:
        raise
    except Exception as exc:
        raise PictureError("That is not a picture this server can read (use JPEG or PNG).") from exc


def save(db, workspace_id: str, created_by: str, data: bytes) -> str:
    """Store an upload; its URL."""
    from app.models import Picture
    from app.storage import get_file_store
    jpeg = square_jpeg(data)
    pid = uuid.uuid4().hex
    key = get_file_store().save(str(workspace_id), f"pictures-{pid}", f"{pid}.jpg", jpeg)
    db.add(Picture(id=pid, workspace_id=str(workspace_id), storage_key=key, created_by=created_by))
    db.commit()
    return url_for(pid)


def read(db, name: str) -> Optional[bytes]:
    """The JPEG of /v1/pictures/<name>, or None."""
    from app.models import Picture
    from app.storage import get_file_store
    m = ID.match(name or "")
    if not m:
        return None
    row = db.get(Picture, m.group(1))
    if row is None:
        return None
    try:
        return get_file_store().read(row.storage_key)
    except Exception:
        return None
