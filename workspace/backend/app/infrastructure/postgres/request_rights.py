"""Same-session facts for agent requests in rooms and Issues."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from sqlalchemy import func, or_, select

from app.business.issue_discussion import IssueSharingReads
from app.business.sharing import GuestLinkFacts, RoomRequestAccess
from app.infrastructure.postgres.conversations import _scope_state, open_read_scope
from app.infrastructure.postgres.issue_discussion import PostgresIssueDiscussionStore, PostgresIssueRequestAccess
from app.infrastructure.postgres.issues import PostgresIssues
from app.models import (
    AgentService, Channel, ChannelAgentSharing, ChannelHumanMember, ChannelMember, ThreadGuest, ThreadGuestLink, User,
    WorkspaceMember, WorkspaceMembership,
)
from app.services.access_model import (
    Principal, active_grants, can_start_agent_thread, can_use_service, channel_participant_emails,
    explicit_agent_access, explain, grants_for_pairs, resource_for_agent,
)
from app.services.guest_identity import GUEST_CAPABILITY, is_guest_agent, is_guest_email
from app.services.personal_assistant import is_personal_channel, is_yumi
from app.services.room_agent_event_access import guest_agent_live


@dataclass(frozen=True)
class RoomBatch:
    people: set[str]
    agents: set[str]
    explicit: set[str]
    thread_grants: dict[str, list]
    sharing_by_owner: dict[str, ChannelAgentSharing]


class PostgresRoomRequestFacts:
    def __init__(self, db, workspace, batch: RoomBatch | None = None):
        self.db = db
        self.workspace = str(workspace)
        self.batch = batch

    def personal_agent(self, agent):
        return is_yumi(self.db, self.workspace, agent.agent_name)

    def personal_room(self, room):
        return is_personal_channel(self.db, room)

    def explicit_act(self, email, agent):
        if self.batch and agent.agent_name in self.batch.agents:
            return agent.agent_name in self.batch.explicit
        principal = Principal("human", email=email, workspace_id=self.workspace)
        return explain(self.db, principal, resource_for_agent(agent), "act", self.workspace,
                       include_thread_sharing=False).allowed

    def people(self, room):
        if self.batch:
            return self.batch.people
        return channel_participant_emails(self.db, room)

    def has_agent(self, room, agent):
        if self.batch and agent.agent_name in self.batch.agents:
            return True
        return self.db.get(ChannelMember, (room.id, agent.agent_name)) is not None

    def room_grants(self, room, agent, email):
        resource = f"{room.id}:{agent.agent_name}"
        if self.batch and agent.agent_name in self.batch.agents:
            return self.batch.thread_grants.get(resource, ())
        return active_grants(self.db, self.workspace, "thread_agent", resource, ("human", email))

    def room_setting(self, room, owner):
        if self.batch:
            return self.batch.sharing_by_owner.get(owner)
        return self.db.get(ChannelAgentSharing, (room.id, owner))


class PostgresGuestAgentRights:
    def __init__(self, db, workspace):
        self.db = db
        self.workspace = workspace

    def is_guest(self, email):
        return is_guest_email(email)

    def guest_owner_can_connect(self, room, agent):
        return guest_agent_live(self.db, self.workspace, room.name, agent)

    def session_link(self, email):
        local = email.strip().lower().split("@", 1)[0]
        if not local.startswith("guest-"):
            return None
        guest = self.db.get(ThreadGuest, local[len("guest-"):])
        if guest is None or guest.revoked_at is not None:
            return None
        link = self.db.get(ThreadGuestLink, guest.link_id)
        if link is None:
            return None
        expires_at = link.expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        return GuestLinkFacts(str(link.workspace_id), link.channel_name, link.revoked_at is not None,
                              link.can_post, expires_at, link.approval_mode)

    def supports_guest_turns(self, agent):
        return GUEST_CAPABILITY in (agent.capabilities or [])

    def supports_scoped_turns(self, agent):
        return "scoped_turns" in (agent.capabilities or [])

    def lists_agent(self, room, agent):
        return any(participant.agent_name == agent.agent_name for participant in (room.participants or []))

    def now(self):
        return datetime.now(timezone.utc)


class PostgresIssueRequestFacts:
    def __init__(self, db, workspace):
        self.db = db
        self.workspace = str(workspace)
        self.issues = IssueSharingReads(PostgresIssues(), PostgresIssueDiscussionStore(), PostgresIssueRequestAccess())

    def request_access_in_room(self, room, agent, email):
        with open_read_scope(self.db, self.workspace):
            issue = self.issues.issue_for_room(room)
        if issue is not None:
            with open_read_scope(self.db, self.workspace):
                return self.issues.request_access(issue, agent, email)

    def issue_for_work(self, room):
        with open_read_scope(self.db, self.workspace):
            return self.issues.issue_for_room(room)

    def issue_people(self, issue):
        with open_read_scope(self.db, self.workspace):
            return self.issues.people(issue)

    def issue_shared_agents(self):
        with open_read_scope(self.db, self.workspace):
            return self.issues.shared_agents()


@contextmanager
def open_room_request_scope(db, workspace):
    yield RoomRequestAccess(PostgresRoomRequestFacts(db, workspace), PostgresGuestAgentRights(db, workspace),
                            PostgresIssueRequestFacts(db, workspace))


def room_request_access(db, workspace, room, agent, email):
    with open_room_request_scope(db, workspace) as operations:
        return operations.room_request_access(str(workspace), room, agent, email)


def room_request_access_for_agents(db, workspace, channel, members, email, people):
    if not members or not email:
        return {}
    ordinary = [member for member in members
                if member.status != "removed" and not is_guest_agent(member) and member.agent_name != "yumi"]
    batch = None
    if ordinary and not is_guest_email(email):
        principal = Principal("human", email=email, workspace_id=str(workspace))
        agents = {member.agent_name for member in ordinary}
        explicit = explicit_agent_access(db, workspace, principal, ordinary)
        thread_grants = defaultdict(list)
        sharing_by_owner = {}
        if email in people and not channel.service_id:
            for grant in grants_for_pairs(db, workspace, [("human", email)], "thread_agent",
                                          [f"{channel.id}:{name}" for name in agents]):
                thread_grants[grant.resource_id].append(grant)
            sharing_by_owner = {setting.owner_email: setting for setting in db.scalars(
                select(ChannelAgentSharing).where(ChannelAgentSharing.channel_id == channel.id)
            )}
        batch = RoomBatch(people, agents, explicit, thread_grants, sharing_by_owner)
    guests = PostgresGuestAgentRights(db, workspace)
    issues = PostgresIssueRequestFacts(db, workspace)
    return {member.agent_name: RoomRequestAccess(
        PostgresRoomRequestFacts(db, workspace, batch if batch and member.agent_name in batch.agents else None),
        guests, issues,
    ).room_request_access(str(workspace), channel, member, email) for member in members}


def shared_agent_names(db, workspace):
    shared = set(db.execute(select(WorkspaceMember.agent_name)
        .join(ChannelMember, ChannelMember.agent_name == WorkspaceMember.agent_name)
        .join(Channel, Channel.id == ChannelMember.channel_id)
        .join(ChannelAgentSharing, ChannelAgentSharing.channel_id == Channel.id)
        .join(ChannelHumanMember, ChannelHumanMember.channel_id == Channel.id)
        .where(WorkspaceMember.workspace_id == str(workspace), Channel.workspace_id == str(workspace),
               WorkspaceMember.status != "removed", Channel.service_id.is_(None),
               ChannelAgentSharing.owner_email == func.lower(WorkspaceMember.owner_email),
               ChannelHumanMember.user_email == ChannelAgentSharing.owner_email,
               or_(ChannelAgentSharing.enabled.is_(True), ChannelAgentSharing.mode == "approval"))
    ).scalars().all())
    shared.update(PostgresIssueRequestFacts(db, workspace).issue_shared_agents())
    return shared


class PostgresSharingProjections:
    def __init__(self, db, workspace):
        self.db = db
        self.workspace = workspace

    def for_room(self, room, agents, requester, people):
        return room_request_access_for_agents(self.db, self.workspace, room, agents, requester, people)

    def shared_agents(self):
        return shared_agent_names(self.db, self.workspace)


@contextmanager
def open_sharing_projections(db, workspace):
    yield PostgresSharingProjections(db, workspace)


class PostgresStarterFacts:
    def agent(self, workspace, name):
        store = _scope_state.get().store
        return store.db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace, WorkspaceMember.agent_name == name,
            WorkspaceMember.status != "removed",
        )).scalar_one_or_none()

    def agent_direct_start(self, workspace, agent):
        store = _scope_state.get().store
        return can_start_agent_thread(store.db, workspace, store.authority.principal, agent)

    def personal_agent(self, workspace, name):
        return is_yumi(_scope_state.get().store.db, workspace, name)

    def service(self, workspace, service_id):
        store = _scope_state.get().store
        return store.db.execute(select(AgentService).where(
            AgentService.workspace_id == workspace, AgentService.id == service_id,
        )).scalar_one_or_none()

    def service_act(self, workspace, service):
        store = _scope_state.get().store
        return can_use_service(store.db, workspace, store.authority.principal, service)


class PostgresServiceAgreements(PostgresStarterFacts):
    def backing_agent(self, workspace, name):
        return _scope_state.get().store.db.get(WorkspaceMember, (workspace, name))

    def reviewer(self, workspace, email):
        db = _scope_state.get().store.db
        return bool(db.execute(select(User.id).join(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace, WorkspaceMembership.role.in_(["owner", "admin", "member"]),
            func.lower(User.email) == email,
        )).first())

    def all_services(self, workspace):
        return _scope_state.get().store.db.execute(select(AgentService).where(
            AgentService.workspace_id == workspace,
        ).order_by(AgentService.created_at)).scalars()

    def save(self, workspace, owner, agreement, service):
        if service is None:
            service = AgentService(workspace_id=workspace, owner_email=owner)
            _scope_state.get().store.db.add(service)
        for name, value in asdict(agreement).items():
            setattr(service, name, value)
        return service
