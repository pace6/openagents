"""Read and persist room facts in the current unit of work."""

from dataclasses import asdict

from sqlalchemy import select

from app.business.rooms import RoomLifecycleKind
from app.business.shared_facts import Room
from app.infrastructure.postgres.conversations import _scope_state
from app.infrastructure.postgres.network_events import _append_event
from app.models import Channel, ChannelHumanMember, ChannelMember, SecurityGroup, Workspace, WorkspaceCollaborator, WorkspaceMember
from app.infrastructure.postgres.access_resources import (
    can_use_agent,
    can_view_channel,
    is_workspace_member,
    resolve_principal,
)
from app.services.access_model import agent_name_from_source, create_grant
from app.services.personal_assistant import is_personal_channel, is_yumi


class PostgresRooms:
    def room(self, name: str, *, lock: bool = False) -> Room | None:
        store = _scope_state.get().store
        query = select(Channel).where(Channel.workspace_id == store.workspace_id, Channel.name == name)
        if lock:
            # Match posting's room lock, which permits a membership insert's FK check.
            query = query.with_for_update(key_share=True).execution_options(populate_existing=True)
        row = store.db.execute(query).scalar_one_or_none()
        if row is None:
            return None
        agents = tuple(self.agent_names(row.id))
        return Room(
            name=row.name,
            id=row.id,
            title=row.title,
            title_manually_set=row.title_manually_set,
            status=row.status,
            visibility=row.visibility,
            personal=is_personal_channel(store.db, row, agent_names=agents),
            owner_email=row.owner_email,
            master_agent=row.master_agent,
            director_email=row.director_email,
            members_can_add_agents=row.members_can_add_agents,
            service_id=row.service_id,
            response_mode=row.response_mode,
            orchestration_mode=row.orchestration_mode,
            orchestration_instruction=row.orchestration_instruction,
            agents=agents,
            created_at=row.created_at,
            last_event_at=row.last_event_at,
        )

    def builtin_assistant(self):
        store = _scope_state.get().store
        return is_yumi(store.db, store.workspace_id, "yumi")

    def create(self, draft):
        store = _scope_state.get().store
        room = Channel(workspace_id=store.workspace_id, status="active", **asdict(draft))
        store.db.add(room)
        store.db.flush()
        return room

    def retire(self, room):
        room.status = "deleted"

    def agent_names(self, room):
        db = _scope_state.get().store.db
        return list(db.scalars(select(ChannelMember.agent_name).where(
            ChannelMember.channel_id == room,
        ).order_by(ChannelMember.agent_name)))

    def agent_membership(self, room, agent):
        db = _scope_state.get().store.db
        return db.execute(select(ChannelMember).where(
            ChannelMember.channel_id == room, ChannelMember.agent_name == agent,
        )).scalar_one_or_none()

    def human_emails(self, room):
        db = _scope_state.get().store.db
        return set(db.scalars(select(ChannelHumanMember.user_email).where(ChannelHumanMember.channel_id == room)))

    def add_person(self, room, email, *, flush=False):
        db = _scope_state.get().store.db
        db.add(ChannelHumanMember(channel_id=room, user_email=email))
        if flush:
            db.flush()

    def add_agent(self, room, name, *, flush=False):
        db = _scope_state.get().store.db
        db.add(ChannelMember(channel_id=room, agent_name=name))
        if flush:
            db.flush()

    def remove_agent(self, member):
        db = _scope_state.get().store.db
        db.delete(member)
        db.flush()

    def save_master(self, room, master):
        db = _scope_state.get().store.db
        db.get(Channel, room).master_agent = master
        db.flush()

    def save_owner(self, room, email, *, add_to_roster):
        db = _scope_state.get().store.db
        db.get(Channel, room).owner_email = email
        if add_to_roster:
            db.add(ChannelHumanMember(channel_id=room, user_email=email))
        db.flush()

    def reassign_master(self, removed, successor):
        store = _scope_state.get().store
        rooms = store.db.execute(select(Channel).where(
            Channel.workspace_id == store.workspace_id,
            Channel.master_agent == removed,
        )).scalars().all()
        for room in rooms:
            room.master_agent = successor
        store.db.flush()

    def append_lifecycle_event(self, event):
        if event.type == RoomLifecycleKind.CREATE:
            _scope_state.get().store.db.flush()
        return _append_event(event)


class PostgresRoomAccess:
    def available_groups(self, ids):
        store = _scope_state.get().store
        return set(store.db.scalars(select(SecurityGroup.id).where(
            SecurityGroup.workspace_id == store.workspace_id, SecurityGroup.id.in_(ids),
        )))

    def ensure_collaborator(self, email, source):
        store = _scope_state.get().store
        existing = store.db.execute(select(WorkspaceCollaborator).where(
            WorkspaceCollaborator.workspace_id == store.workspace_id, WorkspaceCollaborator.email == email,
        )).scalar_one_or_none()
        if existing is None:
            store.db.add(WorkspaceCollaborator(workspace_id=store.workspace_id, email=email, role="editor", added_by=source))

    def grant_room(self, room, group_id, granted_by):
        store = _scope_state.get().store
        create_grant(store.db, store.workspace_id, resource_kind="channel", resource_id=room,
                     grantee_kind="group", grantee_id=group_id, rights=["read", "act"], granted_by=granted_by)

    def workspace_member(self, email):
        store = _scope_state.get().store
        return is_workspace_member(store.db, store.db.get(Workspace, store.workspace_id), email)

    def identify(self, source, token, bearer):
        store = _scope_state.get().store
        return resolve_principal(store.db, store.db.get(Workspace, store.workspace_id), token,
                                 f"Bearer {bearer}" if bearer else None, agent_name=agent_name_from_source(source))

    def agent(self, name):
        store = _scope_state.get().store
        return store.db.get(WorkspaceMember, (store.workspace_id, name))

    def can_view_room(self, actor, room):
        store = _scope_state.get().store
        return can_view_channel(store.db, store.workspace_id, actor, room)

    def can_use_agent(self, actor, agent):
        store = _scope_state.get().store
        return can_use_agent(store.db, store.workspace_id, actor, agent)
