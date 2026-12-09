"""Who of a workspace's people is online, and when the others last used it.

A signed-in person's request to a workspace (access.resolve_user_role) notes
the time on their membership row, at most once a minute per person and
workspace in each worker, in a session of its own so a request's own
transaction is never touched. Business Logic decides who is online from the
stored time. Bots have their own presence (WorkspaceMember.status / heartbeats).
"""
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Dict, Tuple

from sqlalchemy import select, text, update

logger = logging.getLogger(__name__)

NOTE_EVERY_SECONDS = 60

_noted: Dict[Tuple[str, str], float] = {}
_lock = threading.Lock()


def note_seen(workspace_id, email: str) -> None:
    """Note that `email` is using the workspace now; cheap when noted lately."""
    if not workspace_id or not email:
        return
    key = (str(workspace_id), email)
    now = time.monotonic()
    with _lock:
        last = _noted.get(key)
        if last is not None and now - last < NOTE_EVERY_SECONDS:
            return
        _noted[key] = now
    try:
        from app.database import SessionLocal
        from app.models import User, WorkspaceMembership

        with SessionLocal() as db:
            # Never wait on a row the request itself may hold: skip this minute instead.
            db.execute(text("SET LOCAL lock_timeout = '200ms'"))
            db.execute(
                update(WorkspaceMembership)
                .where(
                    WorkspaceMembership.workspace_id == str(workspace_id),
                    WorkspaceMembership.user_id == select(User.id).where(User.email == email).scalar_subquery(),
                )
                .values(last_seen_at=datetime.now(timezone.utc))
            )
            db.commit()
    except Exception as e:  # presence must never fail a request
        logger.warning("presence: could not note %s in %s: %s", email, workspace_id, e)


def forget() -> None:
    """Tests: start with nothing noted."""
    with _lock:
        _noted.clear()
