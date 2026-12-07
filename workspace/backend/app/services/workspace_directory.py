"""Shared Workspace lookup and effective agent presence reads."""

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import config
from app.models import Workspace, WorkspaceMember

AGENT_TIMEOUT = timedelta(seconds=config.AGENT_TIMEOUT_SECONDS)


_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)


def workspace_filter(identifier: str):
    """Build a SQLAlchemy filter for Workspace by ID (UUID) or slug.

    Non-UUID strings are only matched against slug to avoid PostgreSQL
    cast errors on the UUID id column.
    """
    if _UUID_RE.match(identifier):
        return (Workspace.id == identifier) | (Workspace.slug == identifier)
    return Workspace.slug == identifier


def resolve_workspace(db: Session, network: str) -> Optional[Workspace]:
    """Resolve workspace by ID or slug."""
    return db.execute(
        select(Workspace).where(workspace_filter(network))
    ).scalar_one_or_none()


def workspace_by_id(db: Session, workspace_id: str) -> Optional[Workspace]:
    return db.get(Workspace, workspace_id)


def effective_agent_status(member: WorkspaceMember, now: Optional[datetime] = None) -> str:
    """online/offline for an agent row: a stale heartbeat means offline even
    when the row still says online (cloud agents have no heartbeat)."""
    now = now or datetime.now(timezone.utc)
    status = member.status
    is_cloud = (member.agent_type or "").startswith("cloud:")
    if not is_cloud and member.last_heartbeat:
        heartbeat = member.last_heartbeat
        if heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=timezone.utc)
        if (now - heartbeat) > AGENT_TIMEOUT:
            status = "offline"
    return status
