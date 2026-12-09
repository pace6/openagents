"""PostgreSQL reads for the shared Agent and Access ports."""

from sqlalchemy import select

from app.business.access import Principal
from app.business.shared_facts import Agent, Room
from app.infrastructure.postgres.access_resources import can_use_agent, can_view_channel, hidden_channel_names
from app.infrastructure.postgres.conversations import _scope_state
from app.models import WorkspaceMember
from app.services.guest_identity import is_guest_agent
from app.services.personal_assistant import is_yumi


def agent_value(db, workspace, row) -> Agent:
    return Agent(
        agent_name=row.agent_name,
        display_name=row.display_name,
        agent_type=row.agent_type,
        status=row.status,
        owner_email=row.owner_email,
        purpose=row.purpose,
        guest=is_guest_agent(row),
        builtin_assistant=is_yumi(db, workspace, row.agent_name),
        capabilities=tuple(row.capabilities or ()),
    )


class PostgresAgents:
    def agent(self, name: str, *, lock: bool = False) -> Agent | None:
        store = _scope_state.get().store
        query = select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == store.workspace_id, WorkspaceMember.agent_name == name,
        )
        if lock:
            query = query.with_for_update()
        row = store.db.execute(query).scalar_one_or_none()
        return agent_value(store.db, store.workspace_id, row) if row is not None else None

    def builtin_assistant(self) -> bool:
        store = _scope_state.get().store
        return is_yumi(store.db, store.workspace_id, "yumi")


class PostgresAccess:
    def can_view_room(self, viewer: Principal, room: Room) -> bool:
        store = _scope_state.get().store
        return can_view_channel(store.db, store.workspace_id, viewer, room)

    def hidden_rooms(self, viewer: Principal) -> frozenset[str]:
        store = _scope_state.get().store
        return frozenset(hidden_channel_names(store.db, store.workspace_id, viewer))

    def can_use_agent(self, viewer: Principal, agent: Agent, *, room_sharing: bool = True) -> bool:
        store = _scope_state.get().store
        return can_use_agent(store.db, store.workspace_id, viewer, agent, include_thread_sharing=room_sharing)
