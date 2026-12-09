"""Shared Workspace lookup and effective agent presence reads."""

from datetime import datetime, timedelta, timezone
from typing import Optional

from app.access import resolve_workspace as resolve_workspace, workspace_filter as workspace_filter
from app.config import config
from app.models import WorkspaceMember

AGENT_TIMEOUT = timedelta(seconds=config.AGENT_TIMEOUT_SECONDS)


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
