"""Requests to use another person's agent and the recorded owner's decision."""

from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from app.business.access import DecisionActor, Principal, SharedEventAccess
from app.business.approval_cards import STATUS_APPROVED, request_text, resolution_text, serialize
from app.business.approvals import ApprovalRecord, ApprovalWorkspace
from app.business.conversations import UnitOfWork
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.shared_facts import Access, Agents, Room, Rooms
from app.business.sharing import (
    ApprovalPostDraft, RoomRequests, SharingDecisionRefused, SharingMessages, stage_sharing_message,
)


class ConsentScope(StrEnum):
    DIRECT = "agent_sharing_request"
    ROOM = "thread_agent_access_request"


@dataclass(frozen=True)
class ConsentRequest:
    room: str
    agent: str
    requester: str | None
    scope: ConsentScope
    viewer: Principal


@dataclass(frozen=True)
class ConsentDraft:
    room: str
    agent: str
    scope: ConsentScope
    owner: str
    requester: str
    action: str
    details: str


class ConsentRequests(Protocol):
    def pending(self, workspace: str, room: str, agent: str, person: str, scope: ConsentScope) -> ApprovalRecord | None: ...

    def pending_for_agents(self, workspace: str, room: str, agents: Collection[str],
                           person: str) -> tuple[set[str], set[str]]: ...

    def create(self, workspace: str, draft: ConsentDraft) -> ApprovalRecord: ...

    def request_card(self, request: ApprovalRecord, card_id: str) -> None: ...

    def decision_card(self, request: ApprovalRecord, card_id: str) -> None: ...


class ConsentAccess(Protocol):
    def people(self, room: Room) -> Collection[str]: ...

    def attached(self, room: Room, agent: str) -> bool: ...

    def member(self, workspace: ApprovalWorkspace, email: str) -> bool: ...

    def label(self, email: str) -> str: ...

    def owner(self, workspace: str, agent: str) -> str | None: ...


class ConsentGrants(Protocol):
    def grant(self, workspace: str, scope: ConsentScope, room: Room, agent: str,
              requester: str, owner: str, note: str) -> None: ...


class ConsentRefused(SharingDecisionRefused):
    """A refusal reported by the consent request endpoint."""


class ConsentPort(Protocol):
    def request_agent_access(self, workspace: ApprovalWorkspace, query: ConsentRequest) -> dict: ...

    def pending_agent_access(self, workspace: str, room: str, agents: Collection[str],
                             person: str | None) -> tuple[set[str], set[str]]: ...

    def stage_consent_decision(self, workspace: ApprovalWorkspace, request: ApprovalRecord, actor: DecisionActor) -> None: ...


class AgentConsent:
    def __init__(self, work: UnitOfWork, access: ConsentAccess, requests: ConsentRequests,
                 grants: ConsentGrants, messages: SharingMessages, notifications: NotificationStaging,
                 credentials: SharedEventAccess, rooms: Rooms, agents: Agents, room_access: Access,
                 room_requests: RoomRequests):
        self.work = work
        self.access = access
        self.requests = requests
        self.grants = grants
        self.messages = messages
        self.notifications = notifications
        self.credentials = credentials
        self.rooms = rooms
        self.agents = agents
        self.room_access = room_access
        self.room_requests = room_requests

    def _room(self, name):
        """The room, unless it is missing or deleted."""
        room = self.rooms.room(name)
        return room if room is not None and room.status != "deleted" else None

    def pending_agent_access(self, workspace, room, agents, person):
        if not agents or not person:
            return set(), set()
        return self.requests.pending_for_agents(workspace, room, agents, person)

    def request_agent_access(self, workspace, query):
        self.work.open()
        try:
            receipt = self._request(workspace, query)
            # An idempotent request still commits the caller's identity work.
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return serialize(receipt, owner_email=self.access.owner(str(workspace.id), receipt.requested_by))

    def _request(self, workspace, query):
        person = query.requester
        if not person:
            raise ConsentRefused(403, "Sign in to request agent sharing")
        wid = str(workspace.id)
        room = self._room(query.room)
        if room is None or not self.room_access.can_view_room(query.viewer, room):
            raise ConsentRefused(404, "Thread not found")
        member = self.agents.agent(query.agent, lock=True)
        people = self.access.people(room)
        owner = (member.owner_email or "").strip().lower() if member else None
        if (not member or member.status == "removed" or not owner or room.service_id
                or person not in people or owner not in people or not self.access.member(workspace, person)
                or not self.access.attached(room, query.agent)):
            raise ConsentRefused(403, "Join a thread with this agent and its owner to request sharing")
        if self.room_requests.room_request_access(wid, room, member, person) != "no":
            raise ConsentRefused(400, "You already have access to this agent in this thread")
        label = self.access.label(person)
        existing = self.requests.pending(wid, room.name, member.agent_name, person, query.scope)
        if existing:
            return existing

        name = member.display_name or member.agent_name
        if query.scope == ConsentScope.ROOM:
            details = (f"Allow {label} to request work from {name} only in this thread. "
                       "This does not grant direct chat, access in other threads, or access to other agents.")
        else:
            details = (f"Allow {label} to chat directly with {name} and add it to threads. "
                       "This shares only this agent, not other agents or existing private conversations. "
                       "You can revoke access in the agent's sharing settings.")
        request = self.requests.create(wid, ConsentDraft(
            room.name, member.agent_name, query.scope, owner, person, f"Share {name} with {label}", details,
        ))
        card = self._card(workspace, request, person, label, request_text(request), sender_email=person)
        self.requests.request_card(request, card.id)
        if stage_sharing_message(self.credentials, self.messages, workspace, card, allow_refusal=True):
            self._commit()
        self.notifications.notify(wid, NotificationDraft(
            "system:approval", request.action, f"{label} requested access to {name}.",
            priority="high", channel_name=room.name, reason="approval", recipient_email=owner,
            kind="approval", action_ref=request.id,
        ))
        return request

    def stage_consent_decision(self, workspace: ApprovalWorkspace, request: ApprovalRecord, actor: DecisionActor):
        policy = request.policy_requirements or {}
        owner = policy.get("agent_owner")
        person = policy.get("share_requester")
        if actor.id != owner:
            raise SharingDecisionRefused(403, "Only the agent owner may decide this sharing request")
        if request.status == STATUS_APPROVED:
            wid = str(workspace.id)
            member = self.agents.agent(request.requested_by, lock=True)
            room = self._room(request.channel_name)
            people = self.access.people(room) if room else set()
            if (not member or member.status == "removed" or (member.owner_email or "").lower() != owner
                    or not room or person not in people or owner not in people
                    or not self.access.attached(room, request.requested_by) or not self.access.member(workspace, person)):
                raise SharingDecisionRefused(403, "Ownership or thread membership changed; request sharing again")
            scope = ConsentScope(request.kind)
            if policy.get("share_scope") == "thread" and scope != ConsentScope.ROOM:
                raise SharingDecisionRefused(409, "Thread access requires a thread-scoped request")
            self.grants.grant(wid, scope, room, member.agent_name, person, owner, f"Approved sharing request {request.id}")
        card = self._card(workspace, request, actor.id, actor.label, resolution_text(request, actor.label))
        self.requests.decision_card(request, card.id)
        if stage_sharing_message(self.credentials, self.messages, workspace, card, allow_refusal=True):
            self._commit()

    def _card(self, workspace, request, person, label, content, *, sender_email=None):
        payload = {"content": content, "message_type": "approval", "sender_type": "human",
                   "sender_name": label, "approval": serialize(request)}
        if sender_email is not None:
            payload["sender_email"] = sender_email
        return self.messages.prepare(workspace, ApprovalPostDraft(
            f"human:{person}", f"channel/{request.channel_name}", "channel",
            payload,
            {"approval_id": request.id, "target_agents": ["__no_response__"]},
        ))

    def _commit(self):
        self.work.write()
        self.work.commit()
