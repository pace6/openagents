"""Read and persist room facts in the current unit of work."""

from dataclasses import asdict

from sqlalchemy import select

from app.business.room_list import RoomListing
from app.business.rooms import RoomLifecycleKind
from app.business.shared_facts import Room
from app.infrastructure.postgres.conversations import _scope_state
from app.infrastructure.postgres.network_events import _append_event
from app.models import Channel, ChannelHumanMember, ChannelMember, SecurityGroup, Workspace, WorkspaceCollaborator
from app.infrastructure.postgres.access_resources import (
    is_workspace_member,
    resolve_principal,
)
from app.services.access_model import agent_name_from_source, create_grant
from app.services.personal_assistant import is_personal_channel


def room_value(db, row) -> Room:
    agents = tuple(member.agent_name for member in row.participants)
    return Room(
        name=row.name,
        id=row.id,
        title=row.title,
        title_manually_set=row.title_manually_set,
        status=row.status,
        visibility=row.visibility,
        personal=is_personal_channel(db, row),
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
        participants_can_invite=row.participants_can_invite,
    )


class PostgresRooms:
    def room(self, name: str, *, lock: bool = False) -> Room | None:
        store = _scope_state.get().store
        query = select(Channel).where(Channel.workspace_id == store.workspace_id, Channel.name == name)
        if lock:
            # Match posting's room lock, which permits a membership insert's FK check.
            query = query.with_for_update(key_share=True).execution_options(populate_existing=True)
        row = store.db.execute(query).scalar_one_or_none()
        return room_value(store.db, row) if row is not None else None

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

    def save_settings(self, room, settings):
        db = _scope_state.get().store.db
        row = db.get(Channel, room)
        for name in ("icon", "visibility", "participants_can_invite", "members_can_add_agents"):
            if name in settings:
                setattr(row, name, settings[name])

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


class PostgresRoomIcons:
    def uploaded_here(self, icon):
        from app.services.pictures import is_ours

        store = _scope_state.get().store
        return is_ours(store.db, icon, store.workspace_id)


class PostgresRoomDirectory:
    def rooms(self, pinned_by):
        from sqlalchemy import func

        from app.models import ThreadPin
        from app.services.personal_assistant import personal_channels

        store = _scope_state.get().store
        db, workspace = store.db, store.workspace_id
        rows = db.execute(select(Channel).where(
            Channel.workspace_id == workspace, Channel.status != "deleted",
        )).scalars().all()
        people = dict(db.execute(select(ChannelHumanMember.channel_id, func.count()).where(
            ChannelHumanMember.channel_id.in_([row.id for row in rows]),
        ).group_by(ChannelHumanMember.channel_id)).all())
        pinned = set(db.execute(select(ThreadPin.channel_id).join(Channel).where(
            Channel.workspace_id == workspace, ThreadPin.user_email == pinned_by,
        )).scalars()) if pinned_by else set()
        personal = {row.name for row in personal_channels(db, workspace)}
        return [RoomListing(
            name=row.name, title=row.title, icon=row.icon, master_agent=row.master_agent,
            orchestration_mode=row.orchestration_mode, response_mode=row.response_mode,
            orchestration_instruction=row.orchestration_instruction, workflow_id=row.workflow_id,
            agents=tuple(member.agent_name for member in (row.participants or [])),
            created_at=row.created_at, last_event_at=row.last_event_at, status=row.status, starred=row.starred,
            pinned=row.id in pinned, is_channel=row.is_channel, visibility=row.visibility,
            owner_email=row.owner_email, participants_can_invite=row.participants_can_invite,
            members_can_add_agents=row.members_can_add_agents, director_email=row.director_email,
            created_by=row.created_by, forked_from=row.forked_from, personal=row.name in personal,
            people=people.get(row.id, 0),
        ) for row in rows]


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
