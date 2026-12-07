"""A room's or a chat's folder in Files, and the day (pixel-team #151).

Kept apart from services/chat_files so the room's write path
(infrastructure/postgres/room_messages) can move a renamed room's folder
without importing the Files services and what they reach.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select

from app.models import Channel, FileRecord

logger = logging.getLogger(__name__)

ICT = ZoneInfo("Asia/Bangkok")
CHAT = "chat"
_NAME_CHARS = 60


def day(now: Optional[datetime] = None) -> str:
    """The day a file was sent, in Bangkok: 2026-12-07."""
    return (now or datetime.now(timezone.utc)).astimezone(ICT).strftime("%Y-%m-%d")


def segment(text: str, fallback: str) -> str:
    """A name as one folder of a path: no slash, one space at a time, not too long."""
    name = " ".join(str(text or "").replace("/", "-").replace("\\", "-").split())[:_NAME_CHARS].strip()
    return name if name and name not in (".", "..") else fallback


def _holds(db, workspace_id: str, folder: str, *, other_than_room: Optional[str] = None,
           rooms_only: bool = False) -> bool:
    query = select(FileRecord.id).where(
        FileRecord.workspace_id == workspace_id,
        FileRecord.status == "active",
        FileRecord.filename.startswith(f"{folder}/", autoescape=True),
    )
    if other_than_room is not None:
        query = query.where(or_(FileRecord.channel_name.is_(None), FileRecord.channel_name != other_than_room))
    if rooms_only:
        query = query.where(FileRecord.channel_name.is_not(None))
    return db.execute(query.limit(1)).first() is not None


def _free(base: str, taken: Callable[[str], bool]) -> str:
    candidate, n = f"{CHAT}/{base}", 1
    while taken(candidate):
        n += 1
        candidate = f"{CHAT}/{base} ({n})"
    return candidate


def _room(db, workspace_id: str, room: str) -> Optional[Channel]:
    return db.execute(select(Channel).where(
        Channel.workspace_id == workspace_id, Channel.name == room)).scalar_one_or_none()


def _room_folder_now(db, workspace_id: str, room: str) -> Optional[str]:
    """The folder the room's files are in already, if any."""
    path = db.execute(select(FileRecord.filename).where(
        FileRecord.workspace_id == workspace_id,
        FileRecord.status == "active",
        FileRecord.channel_name == room,
        FileRecord.filename.startswith(f"{CHAT}/", autoescape=True),
    ).order_by(FileRecord.created_at.desc()).limit(1)).scalar()
    parts = (path or "").split("/")
    return "/".join(parts[:2]) if len(parts) > 2 else None


def room_folder(db, workspace_id: str, room: str) -> Optional[str]:
    """`chat/<room's title>`, or None when there is no such room."""
    workspace_id = str(workspace_id)
    channel = _room(db, workspace_id, room)
    if channel is None:
        return None
    now = _room_folder_now(db, workspace_id, room)
    if now:
        return now
    return _free(segment(channel.title, "ห้อง"), lambda f: _holds(db, workspace_id, f))


def follow_room_title(db, workspace_id: str, room: str) -> None:
    """After a room's title changed: its folder takes the new title (not committed)."""
    try:
        workspace_id = str(workspace_id)
        channel = _room(db, workspace_id, room)
        now = _room_folder_now(db, workspace_id, room) if channel is not None else None
        if not now:
            return
        base = segment(channel.title, "ห้อง")
        wanted = f"{CHAT}/{base}"
        if now == wanted or (now.startswith(f"{wanted} (") and now.endswith(")")):
            return
        new = _free(base, lambda f: _holds(db, workspace_id, f))
        for record in db.execute(select(FileRecord).where(
                FileRecord.workspace_id == workspace_id, FileRecord.status == "active",
                FileRecord.filename.startswith(f"{now}/", autoescape=True))).scalars():
            record.filename = f"{new}/{record.filename[len(now) + 1:]}"
        db.flush()
    except Exception:
        # A folder's name never stops a room from being renamed.
        logger.exception("chat_files: could not move the folder of room %s", room)


