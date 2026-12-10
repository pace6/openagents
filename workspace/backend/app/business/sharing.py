"""Agent and service request rights used by Sharing and message routing."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from app.business.access import Principal, SharedEventAccess, authorized_message, normalized_email
from app.business.access import agent_service_right as agent_service_right
from app.business.approval_cards import STATUS_APPROVED, request_text, serialize
from app.business.approvals import ApprovalRecord, ApprovalWorkspace, HeldApprovalStaging, TaskSubject, held_approval_draft
from app.business.conversations import Message, UnitOfWork
from app.business.direct_messages import NO_RESPONSE, dm_session_id
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.room_approval import ISSUE_KIND, THREAD_KIND, RequestReviewer
from app.business.room_names import PERSONAL_ONLY
from app.business.shared_facts import Access, Agent, Agents, RequestAgent, Room, Rooms

SharingMode = Literal["no", "yes", "approval"]


class SharingDecisionRefused(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def service_agent_available(agent: RequestAgent | None, owner: str) -> bool:
    return bool(agent and agent.status != "removed" and agent.owner_email == owner)


def acts_as_agent(kind: str, caller: str | None, agent: str) -> bool:
    return kind == "machine" or (kind == "agent" and caller == agent)


def directory_hidden_agents(members: Collection[RequestAgent], granted: set[str], owners: set[str],
                            principal: str, agent: str | None) -> set[str]:
    return {member.agent_name for member in members if member.agent_name not in granted
            and (member.owner_email or "").strip().lower() not in owners
            and not (principal == "agent" and agent == member.agent_name)}


def agent_owned_by(kind: str, email: str | None, owner_email: str | None, agent_owner: str | None) -> bool:
    owner = (agent_owner or "").strip().lower()
    return bool(owner and (owner_email == owner if kind == "agent" else email == owner))


class StartService(Protocol):
    id: str
    name: str
    agent_name: str


class StarterFacts(Protocol):
    # [DRIVEN-PORT]: StarterFacts.service(workspace, service_id)
    def service(self, workspace: str, service_id: str) -> StartService | None:
        """Concept: service startup facts.
        Contract: returns the Workspace's service with the id, or None. No lock.
        """

    # [DRIVEN-PORT]: StarterFacts.service_act(workspace, service)
    def service_act(self, workspace: str, service: StartService) -> bool:
        """Concept: service startup facts.
        Contract: answers whether the request's caller may use the service. No lock.
        """


class StartRefused(SharingDecisionRefused):
    def __init__(self, status, message, *, detail=False):
        super().__init__(status, message)
        self.detail = detail


@dataclass(frozen=True)
class RequestPost:
    """The first message of a request room. `leading_mention` asks for the leading-mention routing rule."""
    room: str
    source: str
    content: str
    sender_email: str
    leading_mention: bool


@dataclass(frozen=True)
class PostedRequest:
    """The staged first message and the notices its after-post hooks need."""
    message: Message
    notices: tuple


@dataclass(frozen=True)
class StartedRequest:
    room: str
    title: str
    agent: str
    posted: PostedRequest


class RequestRooms(Protocol):
    """The room a request starts in, staged in the starter's unit of work."""

    # [DRIVEN-PORT]: RequestRooms.event_write_allowed()
    def event_write_allowed(self) -> bool:
        """Concept: the room a request starts in, staged in the starter's unit of work.
        Contract: answers whether the Workspace's own credential may write events.
        """

    # [DRIVEN-PORT]: RequestRooms.stage_room(source, creation, metadata)
    def stage_room(self, source: str, creation: dict, metadata: dict) -> bool:
        """Concept: the room a request starts in, staged in the starter's unit of work.
        Contract: stages the room and its creation event through room creation staging; False, with
        nothing staged, when the room rules refuse it. The caller owns commit.
        """

    # [DRIVEN-PORT]: RequestRooms.link_service(room, service)
    def link_service(self, room: str, service: str) -> None:
        """Concept: the room a request starts in, staged in the starter's unit of work.
        Contract: stages the room's link to the service. The caller owns commit.
        """

    # [DRIVEN-PORT]: RequestRooms.stage_post(post)
    def stage_post(self, post: RequestPost) -> PostedRequest | None:
        """Concept: the room a request starts in, staged in the starter's unit of work.
        Contract: stages the first message through room post staging, with the Workspace's own credential
        and the leading-mention rule when asked; returns it with its notices, or None, with nothing staged,
        when the room refuses it. The caller owns commit.
        """

    # [DRIVEN-PORT]: RequestRooms.keep_director(room, email)
    def keep_director(self, room: str, email: str) -> None:
        """Concept: the room a request starts in, staged in the starter's unit of work.
        Contract: stages the person as the room's director. The caller owns commit.
        """


def request_title(title: str | None, content: str) -> str:
    """A request room's title: the one asked for, else the start of the first line."""
    asked = (title or "").strip()
    if asked:
        return asked[:120]
    first_line = content.strip().split("\n")[0].strip()
    derived = first_line[:60].rstrip()
    if len(first_line) > 60:
        derived += "..."
    return derived or "New request"


class StarterAccessPort(Protocol):
    def authorize_agent_start(self, workspace: str, viewer: Principal, agent: str,
                              content: str) -> tuple[Agent, str]:
        """Checks that a signed-in person may start a request with the agent directly, and returns the agent
        with the trimmed content. Only this module's start_agent_request calls it.
        """

    def authorize_service_start(self, workspace: str, person: str | None, service_id: str,
                                content: str) -> tuple[StartService, str]:
        """Checks that a signed-in person may use the service, and returns it with the trimmed content.
        Only this module's start_service_request calls it.
        """

    # [DRIVING-PORT]: StarterAccessPort.start_service_request(workspace, viewer, service_id, content)
    def start_service_request(self, workspace: str, viewer: Principal, service_id: str,
                              content: str) -> StartedRequest:
        """Use case: G9.1.
        Concept: a person's request to an agent offered as a service, in a private request room.
        Contract: opens a private room on the service, owned and directed by the person, with the service's
        agent, and posts the request addressed to that agent. The room, the service link and the first
        message each commit in their own unit of work, in that order, so a refused first message leaves the
        room and its link and the caller gets the delivery error. Each step checks the event credential as
        it stages its write. After the first message commits, the poll invalidation, publication, push,
        hosted invocation and Watch follow-up run in that order. It refuses a caller who is not a signed-in person (400), a missing service (404), a service
        the person may not use (403), an empty request (422), and a room or first message the Workspace
        refuses (502). Routers (app/routers/agent_services.py) call it.
        Not guaranteed: one commit for the whole request.
        """

    # [DRIVING-PORT]: StarterAccessPort.start_agent_request(workspace, viewer, agent, content, title, actor_name)
    def start_agent_request(self, workspace: str, viewer: Principal, agent: str, content: str,
                            title: str | None, actor_name: str) -> StartedRequest:
        """Use case: R1.2.
        Concept: a person opening a fresh private room with one agent for a request.
        Contract: opens a private room owned and directed by the person, with the agent, titled as asked or
        from the request's first line, and posts the request mentioning the agent. The room commits before
        the first message, each in its own unit of work, and each checks the event credential as it stages
        its write; the director is set again, and committed, only when the room does not name the person.
        After the first message commits, the follow-ups run as for `start_service_request`. It refuses a caller who is not a signed-in person or an empty request (400), a
        missing or removed agent (404), an agent the person may not use directly or the built-in assistant
        (403), and a room or first message the Workspace refuses (500). Routers (app/routers/sharing.py)
        call it.
        Not guaranteed: one commit for the whole request.
        """


class StarterAccess:
    def __init__(self, facts: StarterFacts, agents: Agents, access: Access, *, work: UnitOfWork | None = None,
                 request_rooms: RequestRooms | None = None, rooms: Rooms | None = None):
        self.facts = facts
        self.agents = agents
        self.access = access
        self.work = work
        self.request_rooms = request_rooms
        self.rooms = rooms

    def start_service_request(self, workspace, viewer, service_id, content):
        """Open a private room on a service and post the request in it.

        The room, the service link and the first message each commit on their own, so a refused first
        message leaves the room and its link.
        """
        service, content = self.authorize_service_start(workspace, viewer.email, service_id, content)
        email = viewer.email
        source = f"human:{email}"
        name = f"service-{uuid.uuid4().hex[:12]}"
        with self._transaction():
            if not (self.request_rooms.event_write_allowed() and self.request_rooms.stage_room(source, {
                "name": name, "title": service.name, "visibility": "private", "owner_email": email,
                "creator_email": email, "human_participants": [email], "participants": [service.agent_name],
                "director_email": email,
            }, {"sender_email": email})):
                raise StartRefused(502, "Could not create the request", detail=True)
            self.work.write()
            self.work.commit()
        with self._transaction():
            self.request_rooms.link_service(name, service.id)
            self.work.write()
            self.work.commit()
        with self._transaction():
            posted = self.request_rooms.event_write_allowed() and self.request_rooms.stage_post(RequestPost(
                name, source, f"@{service.agent_name} {content}", email, leading_mention=True))
            if not posted:
                raise StartRefused(502, "Request created but could not be delivered", detail=True)
            self.work.write()
            self.work.commit()
        return StartedRequest(name, service.name, service.agent_name, posted)

    def start_agent_request(self, workspace, viewer, agent, content, title, actor_name):
        """Open a private room with one agent and post the request in it.

        The room and the first message commit on their own; the director is set again afterwards when the
        room does not name the requester.
        """
        member, content = self.authorize_agent_start(workspace, viewer, agent, content)
        email = viewer.email
        # Today's source names the requester by display name, not by email.
        source = f"human:{actor_name}"
        name = f"session-{uuid.uuid4().hex[:8]}"
        title = request_title(title, content)
        with self._transaction():
            if not (self.request_rooms.event_write_allowed() and self.request_rooms.stage_room(source, {
                "name": name, "title": title, "visibility": "private", "owner_email": email,
                "participants": [member.agent_name], "human_participants": [email], "sender_email": email,
                "director_email": email,
            }, {"sender_email": email})):
                raise StartRefused(500, "Could not create the thread")
            self.work.write()
            self.work.commit()
        mention = f"@{member.agent_name}"
        if not content.lower().startswith(mention.lower()):
            content = f"{mention} {content}"
        with self._transaction():
            posted = self.request_rooms.event_write_allowed() and self.request_rooms.stage_post(RequestPost(
                name, source, content, email, leading_mention=False))
            if not posted:
                raise StartRefused(500, "Thread created but the first message was rejected")
            self.work.write()
            self.work.commit()
        with self._transaction():
            room = self.rooms.room(name)
            if room is not None and room.status == "deleted":
                room = None
            if room is not None and normalized_email(room.director_email) != email:
                self.request_rooms.keep_director(name, email)
                self.work.write()
                self.work.commit()
        return StartedRequest(name, room.title if room is not None and room.title else title,
                              member.agent_name, posted)

    @contextmanager
    def _transaction(self):
        self.work.open()
        try:
            yield
        except Exception:
            self.work.rollback()
            raise

    def authorize_agent_start(self, workspace, viewer, agent, content):
        if not viewer.email:
            raise StartRefused(400, "This action needs a signed-in person")
        content = (content or "").strip()
        if not content:
            raise StartRefused(400, "content is required")
        member = self.agents.agent(agent)
        if member is None or member.status == "removed":
            raise StartRefused(404, "Agent not found")
        # A direct start leaves out room sharing.
        if not self.access.can_use_agent(viewer, member, room_sharing=False):
            raise StartRefused(403, "You do not have access to this agent")
        if member.builtin_assistant:
            raise StartRefused(403, PERSONAL_ONLY, detail=True)
        return member, content

    def authorize_service_start(self, workspace, person, service_id, content):
        if not person:
            raise StartRefused(400, "This action needs a signed-in person")
        service = self.facts.service(workspace, service_id)
        if service is None:
            raise StartRefused(404, "Service not found", detail=True)
        if not self.facts.service_act(workspace, service):
            raise StartRefused(403, "You do not have access to this service", detail=True)
        content = content.strip()
        if not content:
            raise StartRefused(422, "Request is required", detail=True)
        return service, content


class SharingSetting(Protocol):
    enabled: bool
    mode: str


class AgentGrant(Protocol):
    rights: list[str] | None
    granted_by: str | None


@dataclass(frozen=True)
class GuestLinkFacts:
    workspace_id: str
    room: str
    revoked: bool
    can_post: bool
    expires_at: datetime | None
    approval_mode: str | None


class GuestAgentRights(Protocol):
    # [DRIVEN-PORT]: GuestAgentRights.is_guest(email)
    def is_guest(self, email: str | None) -> bool:
        """Concept: guests and the agents they bring or use.
        Contract: answers whether the email is a guest's address.
        """

    # [DRIVEN-PORT]: GuestAgentRights.guest_owner_can_connect(room, agent)
    def guest_owner_can_connect(self, room: Room, agent: Agent) -> bool:
        """Concept: guests and the agents they bring or use.
        Contract: answers whether a guest's agent is live in the room. No lock.
        """

    # [DRIVEN-PORT]: GuestAgentRights.session_link(email)
    def session_link(self, email: str) -> GuestLinkFacts | None:
        """Concept: guests and the agents they bring or use.
        Contract: returns the guest link of a guest address whose guest is not revoked, with its room,
        posting right, expiry and approval mode; None for any other address. No lock.
        """

    # [DRIVEN-PORT]: GuestAgentRights.supports_guest_turns(agent)
    def supports_guest_turns(self, agent: Agent) -> bool:
        """Concept: guests and the agents they bring or use.
        Contract: answers whether the agent declares the guest-turn capability.
        """

    # [DRIVEN-PORT]: GuestAgentRights.supports_scoped_turns(agent)
    def supports_scoped_turns(self, agent: Agent) -> bool:
        """Concept: guests and the agents they bring or use.
        Contract: answers whether the agent declares the scoped-turn capability.
        """

    # [DRIVEN-PORT]: GuestAgentRights.now()
    def now(self) -> datetime:
        """Concept: guests and the agents they bring or use.
        Contract: returns the current time in UTC.
        """


class RoomRequestFacts(Protocol):
    # [DRIVEN-PORT]: RoomRequestFacts.explicit_act(email, agent)
    def explicit_act(self, email: str, agent: Agent) -> bool:
        """Concept: the facts a person's right to ask an agent in a room is decided from.
        Contract: answers whether the person has an act right on the agent outside room sharing. No lock.
        """

    # [DRIVEN-PORT]: RoomRequestFacts.people(room)
    def people(self, room: Room) -> Collection[str]:
        """Concept: the facts a person's right to ask an agent in a room is decided from.
        Contract: returns the email addresses of the room's people. No lock.
        """

    # [DRIVEN-PORT]: RoomRequestFacts.has_agent(room, agent)
    def has_agent(self, room: Room, agent: Agent) -> bool:
        """Concept: the facts a person's right to ask an agent in a room is decided from.
        Contract: answers whether the agent is a member of the room. No lock.
        """

    # [DRIVEN-PORT]: RoomRequestFacts.room_grants(room, agent, email)
    def room_grants(self, room: Room, agent: Agent, email: str) -> Collection[AgentGrant]:
        """Concept: the facts a person's right to ask an agent in a room is decided from.
        Contract: returns the person's active grants on the agent in the room. No lock.
        """

    # [DRIVEN-PORT]: RoomRequestFacts.room_setting(room, owner)
    def room_setting(self, room: Room, owner: str) -> SharingSetting | None:
        """Concept: the facts a person's right to ask an agent in a room is decided from.
        Contract: returns the owner's sharing setting for their agents in the room, or None. No lock.
        """


class IssueRequestFacts(Protocol):
    # [DRIVEN-PORT]: IssueRequestFacts.request_access_in_room(room, agent, email)
    def request_access_in_room(self, room: Room, agent: Agent, email: str) -> SharingMode | None:
        """Concept: an Issue's say over who may ask its agents in its work room.
        Contract: returns the person's request right for the agent set by the Issue the room works on;
        None when the room works on no Issue. No lock.
        """


class RoomRequests(Protocol):
    # [DRIVING-PORT]: RoomRequests.room_request_access(workspace, room, agent, email)
    def room_request_access(self, workspace: str, room: Room | None, agent: Agent | None,
                            email: str | None) -> SharingMode:
        """Use case: S1.6.
        Concept: a person's right to ask an agent in a room: no, yes, or with the owner's approval.
        Contract: answers no for a missing or removed agent or no person. A guest's agent answers yes only
        when it is live in the room and the person is its owner or it supports guest and scoped turns; a
        guest answers yes only through a usable link to that room and an agent that supports guest turns.
        The built-in assistant answers yes only to the owner of a personal room. Otherwise an act right on
        the agent answers yes; then, in a room that is not a service room, a live act grant in the room
        that the owner issued while the person, the owner and the agent are all still attached. For an
        Issue's work room the Issue's right decides next, which needs the person, the owner and the agent
        on the Issue's effective roster; any other linked room has no such fallback. Last, when all three
        are still attached, the owner's sharing setting, in which the old enabled field wins over the mode.
        It reads only. Boundary (app/boundary/sharing.py) and Infrastructure
        (app/infrastructure/postgres/request_rights.py, room_messages.py) call it, and so do Business Logic
        modules.
        """


class SharingProjections(Protocol):
    # [DRIVING-PORT]: SharingProjections.for_room(room, agents, requester, people)
    def for_room(self, room: Room, agents: Collection[Agent], requester: str | None,
                 people: set[str]) -> dict[str, SharingMode]:
        """Use case: S1.6.
        Concept: every agent's request right in a room for one person.
        Contract: returns each agent's right as room_request_access answers it, reading the ordinary agents'
        facts in one batch; empty without agents or a requester. It reads only. Boundary
        (app/boundary/sharing.py) and Infrastructure (app/infrastructure/postgres/request_rights.py) call it.
        """

    # [DRIVING-PORT]: SharingProjections.shared_agents()
    def shared_agents(self) -> set[str]:
        """Use case: S1.5.
        Concept: the agents shared in rooms or by Issues, for discovery.
        Contract: returns the agents not removed whose owner shares them in a room outside a service room
        (on, or with approval), and the agents Issues share. It reads only. Boundary
        (app/boundary/sharing.py) and Infrastructure (app/infrastructure/postgres/request_rights.py) call it.
        Not guaranteed: that a person may act on a listed agent.
        """


@dataclass(frozen=True)
class DiscoverySharingFact:
    agent: str
    status: str | None
    service_room: str | None
    enabled: bool | None
    mode: str | None


class SharingProjectionFacts(Protocol):
    # [DRIVEN-PORT]: SharingProjectionFacts.room_batch(room, agents, requester, people, read_room_sharing)
    def room_batch(self, room: Room, agents: Collection[Agent], requester: str,
                   people: set[str], read_room_sharing: bool) -> RoomRequestFacts:
        """Concept: room and discovery sharing projections.
        Contract: returns the room request facts of the agents read in one batch: the person's explicit act
        rights, and, when read_room_sharing, their grants in the room and each owner's sharing setting. No
        lock.
        """

    # [DRIVEN-PORT]: SharingProjectionFacts.discovery_sharing()
    def discovery_sharing(self) -> Sequence[DiscoverySharingFact]:
        """Concept: room and discovery sharing projections.
        Contract: returns, for each agent attached to a room where its owner is a member and has a sharing
        setting, the agent's status, the room's service and the setting. No lock.
        """

    # [DRIVEN-PORT]: SharingProjectionFacts.issue_shared_agents()
    def issue_shared_agents(self) -> set[str]:
        """Concept: room and discovery sharing projections.
        Contract: returns the agents the Workspace's Issues share. No lock.
        Not guaranteed: an act right for a listed agent.
        """


class SharingProjectionOperations:
    def __init__(self, workspace: str, facts: SharingProjectionFacts, room: RoomRequestFacts,
                 guests: GuestAgentRights, issues: IssueRequestFacts):
        self.workspace = workspace
        self.facts = facts
        self.room = room
        self.guests = guests
        self.issues = issues

    def for_room(self, room, agents, requester, people):
        if not agents or not requester:
            return {}
        ordinary = [agent for agent in agents if agent.status != "removed"
                    and not agent.guest and agent.agent_name != "yumi"]
        batch = None
        if ordinary and not self.guests.is_guest(requester):
            batch = self.facts.room_batch(room, ordinary, requester, people,
                                          requester in people and not room.service_id)
        names = {agent.agent_name for agent in ordinary} if batch is not None else set()
        return {agent.agent_name: RoomRequestAccess(
            batch if agent.agent_name in names else self.room, self.guests, self.issues,
        ).room_request_access(self.workspace, room, agent, requester) for agent in agents}

    def shared_agents(self):
        names = {fact.agent for fact in self.facts.discovery_sharing()
                 if fact.status is not None and fact.status != "removed" and fact.service_room is None
                 and (fact.enabled is True or fact.mode == "approval")}
        names.update(self.facts.issue_shared_agents())
        return names


def sharing_mode(setting: SharingSetting | None) -> SharingMode:
    if setting and getattr(setting, "enabled", False):
        return "yes"
    if setting and setting.mode in ("yes", "approval"):
        return setting.mode
    return "no"


class RoomRequestAccess:
    def __init__(self, rooms: RoomRequestFacts, guests: GuestAgentRights, issues: IssueRequestFacts):
        self.rooms = rooms
        self.guests = guests
        self.issues = issues

    def room_request_access(self, workspace: str, room: Room | None, agent: Agent | None,
                            email: str | None) -> SharingMode:
        if not agent or agent.status == "removed" or not email:
            return "no"
        if self.guests.is_guest(agent.owner_email):
            return "yes" if self._guest_agent(room, agent, email) else "no"
        if self.guests.is_guest(email):
            return "yes" if self._guest_request(workspace, room, agent, email) else "no"
        if agent.builtin_assistant:
            return "yes" if room and room.personal and email.lower() == (room.owner_email or "").lower() else "no"
        if self.rooms.explicit_act(email, agent):
            return "yes"
        if not room or room.service_id:
            return "no"
        owner = (agent.owner_email or "").strip().lower()
        people = self.rooms.people(room)
        attached = email in people and owner in people and self.rooms.has_agent(room, agent)
        if room.status != "deleted" and attached:
            if any("act" in (grant.rights or []) and grant.granted_by == f"human:{owner}"
                   for grant in self.rooms.room_grants(room, agent, email)):
                return "yes"
        issue_right = self.issues.request_access_in_room(room, agent, email)
        if issue_right is not None:
            return issue_right
        if not attached:
            return "no"
        return sharing_mode(self.rooms.room_setting(room, owner))

    def _guest_agent(self, room, agent, email):
        if room is None or not self.guests.guest_owner_can_connect(room, agent):
            return False
        return ((email or "").strip().lower() == (agent.owner_email or "").lower()
                or (self.guests.supports_guest_turns(agent) and self.guests.supports_scoped_turns(agent)))

    def _guest_request(self, workspace, room, agent, email):
        if room is None:
            return False
        link = self.guests.session_link(email)
        if (link is None or link.revoked or not link.can_post or link.workspace_id != workspace
                or link.room != room.name
                or (link.expires_at is not None and link.expires_at <= self.guests.now())):
            return False
        return ((link.approval_mode or "none") != "off" and self.guests.supports_guest_turns(agent)
                and agent.agent_name in room.agents)


@dataclass(frozen=True)
class ApprovalPostDraft:
    source: str
    target: str
    visibility: str
    payload: dict
    metadata: dict


class SharingMessages(Protocol):
    # [DRIVEN-PORT]: SharingMessages.prepare(workspace, draft)
    def prepare(self, workspace: ApprovalWorkspace, draft: ApprovalPostDraft) -> Message:
        """Concept: the approval cards and decisions Sharing posts in a room or a DM.
        Contract: returns a new message from the draft with a fresh id and the current time. It stores
        nothing.
        """

    # [DRIVEN-PORT]: SharingMessages.stage(workspace, message, *, approved_agent, allow_refusal)
    async def stage(self, workspace: ApprovalWorkspace, message: Message, *, approved_agent: str | None = None,
                    allow_refusal: bool = False) -> bool:
        """Concept: the approval cards and decisions Sharing posts in a room or a DM.
        Contract: stages the message through DM or room post staging in the caller's unit of work, addressed
        only to the approved agent when one is given; answers yes. A refused post answers no when
        allow_refusal, and is raised otherwise. The caller owns commit.
        """

    # [DRIVEN-PORT]: SharingMessages.refused(workspace, *, allow_refusal)
    def refused(self, workspace: ApprovalWorkspace, *, allow_refusal: bool) -> None:
        """Concept: the approval cards and decisions Sharing posts in a room or a DM.
        Contract: logs a message the Workspace's credential may not write, and raises the refusal unless
        allow_refusal.
        """


def stage_sharing_message(access: SharedEventAccess, messages: SharingMessages, workspace: ApprovalWorkspace,
                          message: Message, *, approved_agent: str | None = None, allow_refusal=False) -> bool:
    async def stage():
        allowed = authorized_message(message, access.message_credential(workspace))
        if allowed is None:
            messages.refused(workspace, allow_refusal=allow_refusal)
            return False
        return await messages.stage(workspace, allowed, approved_agent=approved_agent, allow_refusal=allow_refusal)

    return asyncio.run(stage())


class HeldReleaseFacts(Protocol):
    # [DRIVEN-PORT]: HeldReleaseFacts.release_people(room, issue_request)
    def release_people(self, room: Room | None, issue_request: bool) -> Collection[str]:
        """Concept: the facts a held request is released with when it is approved.
        Contract: returns the people of the Issue the room works on for an Issue request, otherwise the
        room's people; empty without a room or Issue. No lock.
        """

    # [DRIVEN-PORT]: HeldReleaseFacts.attached(room, agent)
    def attached(self, room: Room, agent: Agent) -> bool:
        """Concept: the facts a held request is released with when it is approved.
        Contract: answers whether the agent is a member of the room. No lock.
        """

    # [DRIVEN-PORT]: HeldReleaseFacts.service_act(workspace, service, person)
    def service_act(self, workspace: str, service: str, person: str | None) -> bool:
        """Concept: the facts a held request is released with when it is approved.
        Contract: answers whether the person may use the service; no for a missing service. No lock.
        """


class HeldTasks(Protocol):
    # [DRIVEN-PORT]: HeldTasks.linked_task(workspace, room)
    def linked_task(self, workspace: str, room: str) -> TaskSubject | None:
        """Concept: the Kanban task a held request pauses and resumes.
        Contract: returns the task the room works on, or None. No lock.
        """

    # [DRIVEN-PORT]: HeldTasks.resume(task)
    def resume(self, task: TaskSubject) -> None:
        """Concept: the Kanban task a held request pauses and resumes.
        Contract: stages the task in progress. The caller owns commit.
        """

    # [DRIVEN-PORT]: HeldTasks.park(task)
    def park(self, task: TaskSubject) -> None:
        """Concept: the Kanban task a held request pauses and resumes.
        Contract: stages the task as needing input. The caller owns commit.
        """


class HeldDecisionWrites(Protocol):
    # [DRIVEN-PORT]: HeldDecisionWrites.update(request, values)
    def update(self, request: ApprovalRecord, values: dict) -> None:
        """Concept: the Approval request a held decision records on.
        Contract: stages the values on the request this unit of work holds. The caller owns commit.
        """

    # [DRIVEN-PORT]: HeldDecisionWrites.flush()
    def flush(self) -> None:
        """Concept: the Approval request a held decision records on.
        Contract: flushes the staged changes. The caller owns commit.
        """


class HoldableMessage(Protocol):
    id: str
    source: str
    target: str
    visibility: str | None
    payload: dict | None
    metadata: dict


class HeldCardCredentialRefused(ValueError):
    pass


async def stage_held_work(message: HoldableMessage, workspace: ApprovalWorkspace, targets: list[str],
                          reviewers: Sequence[RequestReviewer], post_card: Callable[[Message], Awaitable[None]], *,
                          messages: Callable[[ApprovalWorkspace, ApprovalPostDraft], Message], tasks: HeldTasks,
                          approvals: HeldApprovalStaging, notifications: NotificationStaging, after_commit=None,
                          direct_access: SharedEventAccess | None = None):
    message.metadata["target_agents"] = targets or [NO_RESPONSE]
    if not reviewers:
        return message
    room = message.target[8:] if message.target.startswith("channel/") else dm_session_id(message.source, message.target)
    visibility = getattr(message.visibility, "value", message.visibility)
    snapshot = {"source": message.source, "target": message.target, "payload": deepcopy(message.payload),
                "metadata": deepcopy(message.metadata), "visibility": visibility}
    wid = str(workspace.id)
    for reviewer in reviewers:
        request = approvals.create_held(wid, held_approval_draft(
            room, reviewer, (message.payload or {}).get("content", ""), message.id, snapshot,
        ))
        card = messages(workspace, ApprovalPostDraft(
            message.source, message.target, visibility,
            {"content": request_text(request), "message_type": "approval", "approval": serialize(request)},
            {"approval_id": request.id, "target_agents": [NO_RESPONSE]},
        ))
        approvals.update(request, {"request_event_id": card.id})
        if direct_access is not None and not direct_access.event_write_allowed(workspace):
            raise HeldCardCredentialRefused("rejected by guard")
        await post_card(card)
        task = tasks.linked_task(wid, room)
        if task is not None:
            tasks.park(task)
        notifications.notify(wid, NotificationDraft(
            "system:approval", request.action,
            f"Approval from {reviewer.email} is required before {reviewer.display_name or reviewer.agent_name} starts this request.",
            priority="high", channel_name=room, reason="approval", recipient_email=reviewer.email,
            kind="approval", action_ref=request.id,
        ), after_commit=after_commit)
        targets = [target for target in targets if target != reviewer.agent_name]
    message.metadata["target_agents"] = targets or [NO_RESPONSE]
    return message


class HeldWork:
    def __init__(self, access: HeldReleaseFacts, messages: SharingMessages, tasks: HeldTasks, writes: HeldDecisionWrites,
                 credentials: SharedEventAccess, rooms: Rooms, agents: Agents, room_requests: RoomRequests):
        self.access = access
        self.messages = messages
        self.tasks = tasks
        self.writes = writes
        self.credentials = credentials
        self.rooms = rooms
        self.agents = agents
        self.room_requests = room_requests

    def stage_held_decision(self, workspace: ApprovalWorkspace, request: ApprovalRecord, actor_label: str) -> None:
        """In the decision's transaction, stages the release or refusal of held work. An approved room or
        Issue release checks current ownership, membership, attachment and request access; an approved
        service release checks the requester's service act right again; a refusal answers 403 with the
        request still pending. A rejection skips these checks and keeps a parked task parked. An approval
        stages a message addressed to the agent and resumes a parked task. The decision, the message and
        the task change commit together, and a staging failure rolls them back. The poll uses the saved
        message; the hosted invocation after the commit cannot undo the decision.
        """
        requirements = request.policy_requirements
        original = requirements["service_trigger"]
        approved = request.status == STATUS_APPROVED
        wid = str(workspace.id)
        # Any status: a deleted room still releases or refuses its held request.
        room = self.rooms.room(request.channel_name)
        person = (original.get("payload") or {}).get("sender_email")
        if approved and request.kind in (THREAD_KIND, ISSUE_KIND):
            agent = self.agents.agent(request.requested_by)
            owner = requirements.get("agent_owner")
            people = self.access.release_people(room, request.kind == ISSUE_KIND)
            if (not room or not agent or agent.owner_email != owner or person not in people or owner not in people
                    or not self.access.attached(room, agent)
                    or self.room_requests.room_request_access(wid, room, agent, person) == "no"):
                raise SharingDecisionRefused(403, "Agent sharing changed; this request can no longer start.")
        if approved and room and room.service_id and not self.access.service_act(wid, room.service_id, person):
            raise SharingDecisionRefused(403, "Service access was revoked; request cannot start")

        payload = deepcopy(original["payload"]) if approved else {}
        payload.update({"message_type": "chat" if approved else "approval", "approval": serialize(request)})
        payload["content"] = (f"Approved by {actor_label}. Task request:\n{payload.get('content', '')}"
                              if approved else f"Task request rejected by {actor_label}.")
        message = self.messages.prepare(workspace, ApprovalPostDraft(
            original["source"], original["target"], original.get("visibility") or "channel", payload,
            {**original.get("metadata", {}), "approval_id": request.id,
             "target_agents": [request.requested_by] if approved else ["__no_response__"]},
        ))
        self.writes.update(request, {"resolution_event_id": message.id})
        stage_sharing_message(self.credentials, self.messages, workspace, message,
                              approved_agent=request.requested_by if approved else None)
        task = self.tasks.linked_task(wid, request.channel_name)
        if approved and task is not None and task.status == "need_input":
            self.tasks.resume(task)
        self.writes.flush()
