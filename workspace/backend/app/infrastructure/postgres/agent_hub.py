"""Workspace-scoped reads for the agent hub."""

from datetime import datetime, timezone

from sqlalchemy import select

from app.business.access import Principal
from app.business.agent_hub import HubAgent, HubThread
from app.infrastructure.postgres.access_resources import hidden_agent_names, role_for_email
from app.infrastructure.postgres.conversations import _scope_state
from app.models import Channel, Workspace, WorkspaceMember
from app.services.workspace_directory import effective_agent_status


class PostgresHubFacts:
    def usable_agents(self, person: str) -> tuple[HubAgent, ...]:
        store = _scope_state.get().store
        workspace = store.db.get(Workspace, store.workspace_id)
        viewer = Principal("human", email=person, role=role_for_email(store.db, workspace, person),
                           workspace_id=store.workspace_id)
        now = datetime.now(timezone.utc)
        members = store.db.scalars(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == store.workspace_id,
            WorkspaceMember.status != "removed",
        )).all()
        hidden = hidden_agent_names(store.db, store.workspace_id, viewer, members)
        return tuple(
            HubAgent(member.agent_name, effective_agent_status(member, now) or "unknown")
            for member in members if member.agent_name not in hidden
        )

    def started_rooms(self, person: str, limit: int) -> tuple[HubThread, ...]:
        store = _scope_state.get().store
        rooms = store.db.scalars(select(Channel).where(
            Channel.workspace_id == store.workspace_id,
            Channel.created_by.in_([f"human:{person}", person]),
            Channel.status != "deleted",
        ).order_by(Channel.created_at.desc()).limit(limit))
        return tuple(HubThread(room.name, room.title, room.created_at) for room in rooms)
