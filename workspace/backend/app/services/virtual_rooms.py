"""Redis-backed rooms for an owner's private note to a bot."""

import asyncio
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import json
import logging
import time
from uuid import uuid4

from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app import cache
from app.channel_names import ASSISTANT_ROOM_PREFIX as PREFIX, is_assistant_room

TARGET_PREFIX = f"channel/{PREFIX}"
ASSISTANTS = "assistant_agents"
LIFETIME_MS = 2 * 60 * 60 * 1000
IDLE_MS = 10 * 60 * 1000
CONTEXT_BEFORE = 19
CONTEXT_AFTER = 10
logger = logging.getLogger(__name__)


def now_ms() -> int:
    return int(time.time() * 1000)


def is_virtual_target(target: str | None) -> bool:
    return bool(target and target.startswith(TARGET_PREFIX))


@dataclass(frozen=True)
class VirtualRoom:
    name: str
    source: str
    anchor: str
    owner: str
    bot: str
    note: str
    created: int
    confirm_on_completion: bool = False
    touched: int | None = None
    answered: bool = False
    posts: list[dict] = field(default_factory=list)

    @property
    def target(self) -> str:
        return f"channel/{self.name}"

    @property
    def expires(self) -> int:
        end = self.created + LIFETIME_MS
        return min(end, self.touched + IDLE_MS) if self.touched is not None else end


def _key(workspace_id: str, slot: str) -> str:
    return f"ws:{workspace_id}:virtual-room:{slot}"


def _slot(anchor: str, bot: str) -> str:
    return PREFIX + sha256(json.dumps([anchor, bot]).encode()).hexdigest()[:32]


def new_name(anchor: str, bot: str) -> str:
    return f"{_slot(anchor, bot)}-{uuid4().hex}"


def _redis():
    client = cache._lazy_client()
    if client is None:
        raise HTTPException(503, "Virtual rooms are temporarily unavailable")
    return client


def _load(key: str) -> VirtualRoom | None:
    try:
        raw = _redis().get(key)
    except RedisError as exc:
        raise HTTPException(503, "Virtual rooms are temporarily unavailable") from exc
    room = VirtualRoom(**json.loads(raw)) if raw else None
    return room if room is not None and room.expires > now_ms() else None


def find(workspace_id: str, name: str, *, best_effort: bool = False) -> VirtualRoom | None:
    try:
        room = _load(_key(workspace_id, name.rsplit("-", 1)[0]))
    except HTTPException as exc:
        if best_effort and exc.status_code == 503:
            return None
        raise
    return room if room is not None and room.name == name else None


def pending(workspace_id: str, anchor: str, bot: str) -> bool:
    return _load(_key(workspace_id, _slot(anchor, bot))) is not None


def save(workspace_id: str, room: VirtualRoom, *, create: bool = False) -> bool:
    ttl = room.expires - now_ms()
    if ttl <= 0:
        return False
    try:
        return bool(_redis().set(_key(workspace_id, _slot(room.anchor, room.bot)), json.dumps(asdict(room)),
                                 px=ttl, nx=create, xx=not create))
    except RedisError as exc:
        raise HTTPException(503, "Virtual rooms are temporarily unavailable") from exc


def touch(workspace_id: str, room: VirtualRoom, post: dict | None = None, *,
          read: bool = False, answered: bool = False) -> VirtualRoom | None:
    """Called while holding the source event row lock. Never revive an expired room."""
    now = now_ms()
    updated = replace(room, touched=now if read or room.touched is not None else None,
                      answered=room.answered or answered, posts=room.posts + [post] if post else room.posts)
    return updated if room.expires > now and save(workspace_id, updated) else None


def touch_confirmed_read(workspace_id: str, name: str, bot: str, note_id: str) -> None:
    from app.database import SessionLocal
    from app.services.event_store import EventStore, Service

    # Use the same source lock as other room updates, and reload the Redis
    # record under it so a delayed touch cannot overwrite a newer post.
    try:
        with SessionLocal() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET LOCAL lock_timeout = '200ms'"))
            room, _ = EventStore(db, workspace_id, Service()).virtual_source(name, bot, lock=True)
            if room is not None and room.note == note_id:
                touch(workspace_id, room, read=True)
    except OperationalError as exc:
        if "55P03" not in (getattr(exc.orig, "pgcode", None), getattr(exc.orig, "sqlstate", None)):
            raise
        logger.warning("Skipped assistant note read touch because its source lock timed out (workspace %s)", workspace_id)


def finish_activity(db, workspace_id: str, room: VirtualRoom, post: dict | None = None, *,
                    answered: bool = False, close: bool = False) -> None:
    """Re-check the attempt before updating Redis after a durable write."""
    from app.services.event_store import EventStore, Service

    try:
        current, anchor = EventStore(db, workspace_id, Service()).virtual_source(room.name, room.bot, lock=True)
        if current is None:
            return
        if close:
            _redis().delete(_key(workspace_id, _slot(current.anchor, current.bot)))
            metadata = anchor.metadata_ or {}
            chips = metadata.get(ASSISTANTS) or {}
            chip = chips.get(current.bot)
            if chip and not chip.get("delivered"):
                anchor.metadata_ = {**metadata, ASSISTANTS: {**chips, current.bot: {**chip, "missed": True}}}
                db.commit()
                publish_source(anchor)
        else:
            touch(workspace_id, current, post, answered=answered)
    except (HTTPException, RedisError):
        # The DM has already been committed. Redis may have expired or gone away.
        return
    finally:
        db.rollback()


async def commit_upload(db, workspace_id: str, room: VirtualRoom, store, storage_key: str) -> None:
    """Validate again after the file write and before making it visible."""
    from app.services.event_store import EventStore, Service

    wid = str(workspace_id)
    try:
        current, _ = EventStore(db, wid, Service()).virtual_source(room.name, room.bot, lock=True)
        if current is None or touch(wid, current) is None:
            raise HTTPException(410, "Room no longer exists")
    except HTTPException:
        db.rollback()
        await asyncio.to_thread(store.delete, storage_key)
        raise
    db.commit()


def snapshot(row) -> dict:
    return {"id": row.id, "type": row.type, "source": row.source, "target": row.target,
            "payload": row.payload, "metadata": wire_metadata(row), "timestamp": row.timestamp,
            "visibility": row.visibility}


def wire_metadata(row) -> dict:
    return public_metadata(row.target, row.metadata_)


def public_metadata(target: str, metadata: dict | None) -> dict:
    metadata = metadata or {}
    if is_virtual_target(target) and "virtual_receipts" in metadata:
        return {key: value for key, value in metadata.items() if key != "virtual_receipts"}
    return metadata


def publish_source(row):
    publish_snapshot(row.network_id, snapshot(row))


def publish_snapshot(workspace_id, event):
    cache.publish_event(f"ws:{workspace_id}:events", json.dumps(event, default=str).encode())


def describe_attachments(payload: dict) -> str:
    files = [f"{item.get('filename') or 'file'} (file_id: {item.get('fileId') or item.get('file_id')})"
             for item in (payload.get("attachments") or []) if isinstance(item, dict)
             and (item.get("fileId") or item.get("file_id"))]
    return "\nAttachments: " + ", ".join(files) if files else ""


def upload_room(workspace_id: str, name: str | None, bot: str | None):
    if not is_assistant_room(name):
        return None
    room = find(str(workspace_id), name)
    if not room or room.bot != bot:
        raise HTTPException(410, "Room no longer exists")
    return room


def presence_room(workspace_id: str, name: str, bot: str) -> str | None:
    if not is_assistant_room(name):
        return name
    from app.services.people_notify import dm_session_id

    room = find(workspace_id, name, best_effort=True)
    return dm_session_id(f"human:{room.owner}", f"openagents:{bot}") if room and room.bot == bot else None
