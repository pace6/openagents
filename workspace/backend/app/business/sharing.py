"""Agent and service request rights used by Sharing and message routing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from app.business.access import SharedEventAccess, authorized_message
from app.business.approval_cards import STATUS_APPROVED, request_text, serialize
from app.business.approvals import ApprovalRecord, ApprovalWorkspace, HeldApprovalStaging, TaskSubject, held_approval_draft
from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE, dm_session_id
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.room_approval import ISSUE_KIND, THREAD_KIND, RequestReviewer
from app.business.room_names import PERSONAL_ONLY

SharingMode = Literal["no", "yes", "approval"]


class SharingDecisionRefused(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True, slots=True)
class Explanation:
    allowed: bool
    reason: str
    text: str

    def as_dict(self) -> dict:
        return {"allowed": self.allowed, "reason": self.reason, "text": self.text}


class ResourceGrantFact(Protocol):
    grantee_kind: str
    grantee_id: str
    granted_by: str | None
    rights: list[str] | None


class AgentRights(Protocol):
    def assistant(self) -> bool | None: ...

    def owns_resource(self) -> bool: ...

    def grants(self) -> Collection[ResourceGrantFact]: ...

    def group_label(self, group: str) -> str: ...

    def shared_in_room(self) -> bool: ...

    def owner_access(self) -> tuple[str, Explanation] | None: ...


def grants_right(rights, right: str) -> bool:
    rights = rights or []
    return right in rights or (right == "read" and "act" in rights)


def agent_service_right(facts: AgentRights, *, kind: str, principal: str, admin: bool,
                        visibility: str | None, right: str, workspace: bool, inherit: bool,
                        include_thread_sharing: bool) -> Explanation:
    if principal == "machine":
        return Explanation(True, "machine", "Machine credential without agent identity (legacy full access).")
    assistant = facts.assistant() if kind == "agent" else None
    if assistant is not None:
        return Explanation(assistant and right in ("read", "act"), "personal",
                           "Yumi is a personal assistant and cannot be shared.")
    if facts.owns_resource():
        return Explanation(True, "owner", "You own this.")
    if visibility == "public" and right in ("read", "act"):
        return Explanation(True, "public", "This is public to everyone in the workspace.")
    if workspace:
        grants = facts.grants()
        direct = next((grant for grant in grants if grant.grantee_kind != "group" and grants_right(grant.rights, right)), None)
        if direct:
            if principal == "agent" and direct.grantee_kind == "human":
                return Explanation(True, "inherited_from_owner",
                                   f"Your owner ({direct.grantee_id}) was granted access, and you inherit it.")
            return Explanation(True, "grant", f"You were granted access by {direct.granted_by or 'the owner'}.")
        group = next((grant for grant in grants if grant.grantee_kind == "group" and grants_right(grant.rights, right)), None)
        if group:
            name = facts.group_label(group.grantee_id)
            return Explanation(True, f"group:{name}", f"Granted to the group “{name}”, which includes you.")
    if include_thread_sharing and kind == "agent" and right in ("read", "act") and workspace and facts.shared_in_room():
        return Explanation(True, "thread_sharing", "The owner shared this agent with the people in your thread.")
    if principal == "agent" and inherit:
        owner = facts.owner_access()
        if owner is not None:
            email, inherited = owner
            if inherited.allowed:
                return Explanation(True, "inherited_from_owner",
                                   f"Your owner ({email}) can access this ({inherited.reason}); you inherit it.")
    if admin and principal == "human":
        return Explanation(False, "admin_metadata", "Admins see only metadata of private things; the owner can share it.")
    return Explanation(False, "denied", "You do not have access to this.")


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


class RequestRoom(Protocol):
    id: str
    name: str
    status: str
    owner_email: str | None
    service_id: str | None


class StartService(Protocol):
    id: str
    name: str
    agent_name: str


class StarterFacts(Protocol):
    def agent(self, workspace: str, name: str) -> RequestAgent | None: ...

    def agent_direct_start(self, workspace: str, agent: RequestAgent) -> bool: ...

    def personal_agent(self, workspace: str, name: str) -> bool: ...

    def service(self, workspace: str, service_id: str) -> StartService | None: ...

    def service_act(self, workspace: str, service: StartService) -> bool: ...


class StartRefused(SharingDecisionRefused):
    def __init__(self, status, message, *, detail=False):
        super().__init__(status, message)
        self.detail = detail


class StarterAccessPort(Protocol):
    def authorize_agent_start(self, workspace: str, person: str | None, agent: str,
                              content: str) -> tuple[RequestAgent, str]: ...

    def authorize_service_start(self, workspace: str, person: str | None, service_id: str,
                                content: str) -> tuple[StartService, str]: ...


class StarterAccess:
    def __init__(self, facts: StarterFacts):
        self.facts = facts

    def authorize_agent_start(self, workspace, person, agent, content):
        if not person:
            raise StartRefused(400, "This action needs a signed-in person")
        content = (content or "").strip()
        if not content:
            raise StartRefused(400, "content is required")
        member = self.facts.agent(workspace, agent)
        if member is None:
            raise StartRefused(404, "Agent not found")
        if not self.facts.agent_direct_start(workspace, member):
            raise StartRefused(403, "You do not have access to this agent")
        if self.facts.personal_agent(workspace, member.agent_name):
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

    def guest_owner_can_connect(self, room: RequestRoom, agent: RequestAgent) -> bool: ...

    def session_link(self, email: str) -> GuestLinkFacts | None: ...

    def supports_guest_turns(self, agent: RequestAgent) -> bool: ...

    def supports_scoped_turns(self, agent: RequestAgent) -> bool: ...

    def lists_agent(self, room: RequestRoom, agent: RequestAgent) -> bool: ...

    def now(self) -> datetime: ...


class RoomRequestFacts(Protocol):
    def personal_agent(self, agent: RequestAgent) -> bool: ...

    def personal_room(self, room: RequestRoom) -> bool: ...

    def explicit_act(self, email: str, agent: RequestAgent) -> bool: ...

    def people(self, room: RequestRoom) -> Collection[str]: ...

    def has_agent(self, room: RequestRoom, agent: RequestAgent) -> bool: ...

    def room_grants(self, room: RequestRoom, agent: RequestAgent, email: str) -> Collection[AgentGrant]: ...

    def room_setting(self, room: RequestRoom, owner: str) -> SharingSetting | None: ...


class IssueRequestFacts(Protocol):
    def request_access_in_room(self, room: RequestRoom, agent: RequestAgent, email: str) -> SharingMode | None: ...


class RoomRequests(Protocol):
    def room_request_access(self, workspace: str, room: RequestRoom | None, agent: RequestAgent | None,
                            email: str | None) -> SharingMode: ...


class SharingProjections(Protocol):
    def for_room(self, room: RequestRoom, agents: Collection[RequestAgent], requester: str | None,
                 people: set[str]) -> dict[str, SharingMode]: ...

    def shared_agents(self) -> set[str]: ...


@dataclass(frozen=True)
class DiscoverySharingFact:
    agent: str
    status: str | None
    service_room: str | None
    owner_matches: bool | None
    enabled: bool | None
    mode: str | None


class SharingProjectionFacts(Protocol):
    def is_guest_agent(self, agent: RequestAgent) -> bool: ...

    def room_batch(self, room: RequestRoom, agents: Collection[RequestAgent], requester: str,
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
                    and not self.facts.is_guest_agent(agent) and agent.agent_name != "yumi"]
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
                 and fact.owner_matches and (fact.enabled is True or fact.mode == "approval")}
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

    def room_request_access(self, workspace: str, room: RequestRoom | None, agent: RequestAgent | None,
                            email: str | None) -> SharingMode:
        if not agent or agent.status == "removed" or not email:
            return "no"
        if self.guests.is_guest(agent.owner_email):
            return "yes" if self._guest_agent(room, agent, email) else "no"
        if self.guests.is_guest(email):
            return "yes" if self._guest_request(workspace, room, agent, email) else "no"
        if self.rooms.personal_agent(agent):
            return "yes" if room and self.rooms.personal_room(room) and email.lower() == (room.owner_email or "").lower() else "no"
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
                and self.guests.lists_agent(room, agent))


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
    def room(self, workspace: str, name: str) -> RequestRoom | None: ...

    def agent(self, workspace: str, name: str) -> RequestAgent | None: ...

    def release_people(self, room: RequestRoom | None, issue_request: bool) -> Collection[str]: ...

    def attached(self, room: RequestRoom, agent: RequestAgent) -> bool: ...

    def room_request_access(self, workspace: str, room: RequestRoom, agent: RequestAgent,
                            person: str | None) -> SharingMode: ...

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
                 credentials: SharedEventAccess):
        self.access = access
        self.messages = messages
        self.tasks = tasks
        self.writes = writes
        self.credentials = credentials

    def stage_held_decision(self, workspace: ApprovalWorkspace, request: ApprovalRecord, actor_label: str) -> None:
        requirements = request.policy_requirements
        original = requirements["service_trigger"]
        approved = request.status == STATUS_APPROVED
        wid = str(workspace.id)
        room = self.access.room(wid, request.channel_name)
        person = (original.get("payload") or {}).get("sender_email")
        if approved and request.kind in (THREAD_KIND, ISSUE_KIND):
            agent = self.access.agent(wid, request.requested_by)
            owner = requirements.get("agent_owner")
            people = self.access.release_people(room, request.kind == ISSUE_KIND)
            if (not room or not agent or agent.owner_email != owner or person not in people or owner not in people
                    or not self.access.attached(room, agent)
                    or self.access.room_request_access(wid, room, agent, person) == "no"):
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
