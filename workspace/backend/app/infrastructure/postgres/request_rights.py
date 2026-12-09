"""Same-session facts for agent requests in rooms and Issues."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.business.issue_discussion import IssueSharingReads
from app.business.sharing import DiscoverySharingFact, GuestLinkFacts, RoomRequestAccess, SharingProjectionOperations
from app.infrastructure.postgres.conversations import _scope_state, open_read_scope
from app.infrastructure.postgres.issue_discussion import PostgresIssueDiscussionStore, PostgresIssueRequestAccess
from app.infrastructure.postgres.issues import PostgresIssues
from app.infrastructure.postgres.rooms import room_value
from app.infrastructure.postgres.shared_facts import agent_value
from app.models import (
    AgentService, Channel, ChannelAgentSharing, ChannelHumanMember, ChannelMember, ThreadGuest, ThreadGuestLink, User,
    WorkspaceMember, WorkspaceMembership,
)
from app.infrastructure.postgres.access_resources import (
    Principal,
    active_grants,
    can_use_service,
    channel_participant_emails,
    explicit_agent_access,
    explain,
    grants_for_pairs,
    resource_for_agent,
)
from app.services.guest_identity import GUEST_CAPABILITY, is_guest_email
from app.infrastructure.postgres.access_resources import guest_agent_live


@dataclass(frozen=True)
class RoomBatch:
    people: set[str]
    agents: set[str]
    explicit: set[str]
    thread_grants: dict[str, list]
    sharing_by_owner: dict[str, ChannelAgentSharing]


def _store():
    return _scope_state.get().store


class PostgresRoomRequestFacts:
    def __init__(self, batch: RoomBatch | None = None):
        self.batch = batch

    @property
    def db(self):
        return _store().db

    @property
    def workspace(self):
        return str(_store().workspace_id)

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
    def is_guest(self, email):
        return is_guest_email(email)

    def guest_owner_can_connect(self, room, agent):
        store = _store()
        return guest_agent_live(store.db, store.workspace_id, room.name, agent)

    def session_link(self, email):
        local = email.strip().lower().split("@", 1)[0]
        if not local.startswith("guest-"):
            return None
        db = _store().db
        guest = db.get(ThreadGuest, local[len("guest-"):])
        if guest is None or guest.revoked_at is not None:
            return None
        link = db.get(ThreadGuestLink, guest.link_id)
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

    def now(self):
        return datetime.now(timezone.utc)


class PostgresIssueRequestFacts:
    """Issue facts on the given session, or on the current scope's when none is given."""

    def __init__(self, db=None, workspace=None):
        self._db = db
        self._workspace = workspace
        self.issues = IssueSharingReads(PostgresIssues(), PostgresIssueDiscussionStore(), PostgresIssueRequestAccess())

    @property
    def db(self):
        return self._db if self._db is not None else _store().db

    @property
    def workspace(self):
        return str(self._workspace if self._db is not None else _store().workspace_id)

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


room_requests = RoomRequestAccess(PostgresRoomRequestFacts(), PostgresGuestAgentRights(), PostgresIssueRequestFacts())


@contextmanager
def open_room_request_scope(db, workspace):
    with open_read_scope(db, workspace):
        yield room_requests


def _room(db, row):
    return room_value(db, row) if row is not None else None


def _agent(db, workspace, row):
    return agent_value(db, str(workspace), row) if row is not None else None


def room_request_access(db, workspace, room, agent, email):
    """The request right for a room and agent row an older service still holds."""
    with open_room_request_scope(db, workspace) as operations:
        return operations.room_request_access(str(workspace), _room(db, room), _agent(db, workspace, agent), email)


class PostgresSharingProjectionFacts:
    def __init__(self, issues):
        self.issues = issues

    def room_batch(self, channel, members, email, people, read_room_sharing):
        store = _store()
        db, workspace = store.db, store.workspace_id
        principal = Principal("human", email=email, workspace_id=str(workspace))
        agents = {member.agent_name for member in members}
        explicit = explicit_agent_access(db, workspace, principal, members)
        thread_grants = defaultdict(list)
        sharing_by_owner = {}
        if read_room_sharing:
            for grant in grants_for_pairs(db, workspace, [("human", email)], "thread_agent",
                                          [f"{channel.id}:{name}" for name in agents]):
                thread_grants[grant.resource_id].append(grant)
            sharing_by_owner = {setting.owner_email: setting for setting in db.scalars(
                select(ChannelAgentSharing).where(ChannelAgentSharing.channel_id == channel.id)
            )}
        return PostgresRoomRequestFacts(RoomBatch(people, agents, explicit, thread_grants, sharing_by_owner))

    def discovery_sharing(self):
        store = _store()
        wid = str(store.workspace_id)
        rows = store.db.execute(select(
            WorkspaceMember.agent_name, WorkspaceMember.status, Channel.service_id,
            ChannelAgentSharing.enabled, ChannelAgentSharing.mode,
        ).join(ChannelMember, ChannelMember.agent_name == WorkspaceMember.agent_name)
            .join(Channel, Channel.id == ChannelMember.channel_id)
            .join(ChannelAgentSharing, (ChannelAgentSharing.channel_id == Channel.id)
                  & (ChannelAgentSharing.owner_email == func.lower(WorkspaceMember.owner_email)))
            .join(ChannelHumanMember, (ChannelHumanMember.channel_id == Channel.id)
                  & (ChannelHumanMember.user_email == ChannelAgentSharing.owner_email))
            .where(WorkspaceMember.workspace_id == wid, Channel.workspace_id == wid))
        return [DiscoverySharingFact(*row) for row in rows]

    def issue_shared_agents(self):
        return self.issues.issue_shared_agents()


class PostgresSharingProjections:
    """The sharing projections, for the room and agent rows a router still holds."""

    def __init__(self, operations, db, workspace):
        self.operations = operations
        self.db = db
        self.workspace = workspace

    def for_room(self, room, agents, requester, people):
        return self.operations.for_room(_room(self.db, room), [_agent(self.db, self.workspace, row) for row in agents],
                                        requester, people)

    def shared_agents(self):
        return self.operations.shared_agents()


@contextmanager
def open_sharing_projections(db, workspace):
    issues = PostgresIssueRequestFacts()
    with open_read_scope(db, workspace):
        yield PostgresSharingProjections(SharingProjectionOperations(
            str(workspace), PostgresSharingProjectionFacts(issues), PostgresRoomRequestFacts(),
            PostgresGuestAgentRights(), issues,
        ), db, workspace)


class PostgresStarterFacts:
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
