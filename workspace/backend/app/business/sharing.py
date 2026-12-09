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
from app.business.shared_facts import Access, Agent, Agents, Room, Rooms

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


class RequestAgent(Protocol):
    agent_name: str
    status: str
    owner_email: str | None


class StartService(Protocol):
    id: str
    name: str
    agent_name: str


class StarterFacts(Protocol):
    def service(self, workspace: str, service_id: str) -> StartService | None: ...

    def service_act(self, workspace: str, service: StartService) -> bool: ...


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

    def event_write_allowed(self) -> bool:
        """Whether the Workspace's own credential may write events (SharedEventAccess.event_write_allowed)."""
        ...

    def stage_room(self, source: str, creation: dict, metadata: dict) -> bool:
        """Stage the room and its create event; False when the room rules refuse it, with nothing staged."""
        ...

    def link_service(self, room: str, service: str) -> None: ...

    def stage_post(self, post: RequestPost) -> PostedRequest | None:
        """Stage the first message; None when the room refuses it, with nothing staged."""
        ...

    def keep_director(self, room: str, email: str) -> None: ...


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
                              content: str) -> tuple[Agent, str]: ...

    def authorize_service_start(self, workspace: str, person: str | None, service_id: str,
                                content: str) -> tuple[StartService, str]: ...

    def start_service_request(self, workspace: str, viewer: Principal, service_id: str,
                              content: str) -> StartedRequest: ...

    def start_agent_request(self, workspace: str, viewer: Principal, agent: str, content: str,
                            title: str | None, actor_name: str) -> StartedRequest: ...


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
    def is_guest(self, email: str | None) -> bool: ...

    def guest_owner_can_connect(self, room: Room, agent: Agent) -> bool: ...

    def session_link(self, email: str) -> GuestLinkFacts | None: ...

    def supports_guest_turns(self, agent: Agent) -> bool: ...

    def supports_scoped_turns(self, agent: Agent) -> bool: ...

    def now(self) -> datetime: ...


class RoomRequestFacts(Protocol):
    def explicit_act(self, email: str, agent: Agent) -> bool: ...

    def people(self, room: Room) -> Collection[str]: ...

    def has_agent(self, room: Room, agent: Agent) -> bool: ...

    def room_grants(self, room: Room, agent: Agent, email: str) -> Collection[AgentGrant]: ...

    def room_setting(self, room: Room, owner: str) -> SharingSetting | None: ...


class IssueRequestFacts(Protocol):
    def request_access_in_room(self, room: Room, agent: Agent, email: str) -> SharingMode | None: ...


class RoomRequests(Protocol):
    def room_request_access(self, workspace: str, room: Room | None, agent: Agent | None,
                            email: str | None) -> SharingMode: ...


class SharingProjections(Protocol):
    def for_room(self, room: Room, agents: Collection[Agent], requester: str | None,
                 people: set[str]) -> dict[str, SharingMode]: ...

    def shared_agents(self) -> set[str]: ...


@dataclass(frozen=True)
class DiscoverySharingFact:
    agent: str
    status: str | None
    service_room: str | None
    enabled: bool | None
    mode: str | None


class SharingProjectionFacts(Protocol):
    def room_batch(self, room: Room, agents: Collection[Agent], requester: str,
                   people: set[str], read_room_sharing: bool) -> RoomRequestFacts: ...

    def discovery_sharing(self) -> Sequence[DiscoverySharingFact]: ...

    def issue_shared_agents(self) -> set[str]: ...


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
    def prepare(self, workspace: ApprovalWorkspace, draft: ApprovalPostDraft) -> Message: ...

    async def stage(self, workspace: ApprovalWorkspace, message: Message, *, approved_agent: str | None = None,
                    allow_refusal: bool = False) -> bool: ...

    def refused(self, workspace: ApprovalWorkspace, *, allow_refusal: bool) -> None: ...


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
    def release_people(self, room: Room | None, issue_request: bool) -> Collection[str]: ...

    def attached(self, room: Room, agent: Agent) -> bool: ...

    def service_act(self, workspace: str, service: str, person: str | None) -> bool: ...


class HeldTasks(Protocol):
    def linked_task(self, workspace: str, room: str) -> TaskSubject | None: ...

    def resume(self, task: TaskSubject) -> None: ...

    def park(self, task: TaskSubject) -> None: ...


class HeldDecisionWrites(Protocol):
    def update(self, request: ApprovalRecord, values: dict) -> None: ...

    def flush(self) -> None: ...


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
