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
    # [DRIVEN-PORT]: ConsentRequests.pending(workspace, room, agent, person, scope)
    def pending(self, workspace: str, room: str, agent: str, person: str, scope: ConsentScope) -> ApprovalRecord | None:
        """Concept: the agent consent request held for the recorded owner's decision.
        Contract: returns the person's first pending request for the agent in the room with the given scope,
        or None. It reads in the caller's unit of work. No lock.
        """

    # [DRIVEN-PORT]: ConsentRequests.pending_for_agents(workspace, room, agents, person)
    def pending_for_agents(self, workspace: str, room: str, agents: Collection[str],
                           person: str) -> tuple[set[str], set[str]]:
        """Concept: the agent consent request held for the recorded owner's decision.
        Contract: returns two sets from the named agents: those the person has a pending direct request for
        in the room, and those the person has a pending room-scoped request for. No lock.
        """

    # [DRIVEN-PORT]: ConsentRequests.create(workspace, draft)
    def create(self, workspace: str, draft: ConsentDraft) -> ApprovalRecord:
        """Concept: the agent consent request held for the recorded owner's decision.
        Contract: stages a pending request with no deadline, addressed to the agent's owner as its only
        required reviewer, flushes it and returns it in the caller's unit of work.
        Not guaranteed: a commit.
        """

    # [DRIVEN-PORT]: ConsentRequests.request_card(request, card_id)
    def request_card(self, request: ApprovalRecord, card_id: str) -> None:
        """Concept: the agent consent request held for the recorded owner's decision.
        Contract: stores the request card's id on the loaded request, in the caller's unit of work.
        Not guaranteed: a commit.
        """

    # [DRIVEN-PORT]: ConsentRequests.decision_card(request, card_id)
    def decision_card(self, request: ApprovalRecord, card_id: str) -> None:
        """Concept: the agent consent request held for the recorded owner's decision.
        Contract: stores the decision card's id on the loaded request, in the caller's unit of work.
        Not guaranteed: a commit.
        """


class ConsentAccess(Protocol):
    # [DRIVEN-PORT]: ConsentAccess.people(room)
    def people(self, room: Room) -> Collection[str]:
        """Concept: the people and agent facts an agent consent request is checked against.
        Contract: returns the email addresses of the room's person members. It reads in the caller's unit of
        work. No lock.
        Not guaranteed: that the room's people stay as read.
        """

    # [DRIVEN-PORT]: ConsentAccess.attached(room, agent)
    def attached(self, room: Room, agent: str) -> bool:
        """Concept: the people and agent facts an agent consent request is checked against.
        Contract: reports whether the agent is a member of the room. No lock.
        Not guaranteed: that the agent's attachment stays as read.
        """

    # [DRIVEN-PORT]: ConsentAccess.member(workspace, email)
    def member(self, workspace: ApprovalWorkspace, email: str) -> bool:
        """Concept: the people and agent facts an agent consent request is checked against.
        Contract: reports whether the email belongs to a Workspace member, by a membership record or by the
        legacy creator or collaborator match. No lock.
        Not guaranteed: that the membership stays as read.
        """

    # [DRIVEN-PORT]: ConsentAccess.label(email)
    def label(self, email: str) -> str:
        """Concept: the people and agent facts an agent consent request is checked against.
        Contract: returns the person's display name, or the email when no name is stored.
        """

    # [DRIVEN-PORT]: ConsentAccess.owner(workspace, agent)
    def owner(self, workspace: str, agent: str) -> str | None:
        """Concept: the people and agent facts an agent consent request is checked against.
        Contract: returns the email of the agent's owner in the Workspace, or None.
        """


class ConsentGrants(Protocol):
    # [DRIVEN-PORT]: ConsentGrants.grant(workspace, scope, room, agent, requester, owner, note)
    def grant(self, workspace: str, scope: ConsentScope, room: Room, agent: str,
              requester: str, owner: str, note: str) -> None:
        """Concept: the recorded owner's grant of an agent to the requesting person.
        Contract: stages read and act for the requesting person, on the agent for a direct request or on the
        room-agent pair for a room-scoped one, and records the recorded owner as grantor with the given note,
        in the caller's unit of work. It leaves an identical active grant in place, flushes a new one, and
        refuses a direct grant of the built-in assistant.
        Not guaranteed: a commit, a grant on denial or a released work request.
        """


class ConsentRefused(SharingDecisionRefused):
    """A refusal reported by the consent request endpoint."""


class ConsentPort(Protocol):
    # [DRIVING-PORT]: ConsentPort.request_agent_access(workspace, query)
    def request_agent_access(self, workspace: ApprovalWorkspace, query: ConsentRequest) -> dict:
        """Use case: S1.11.
        Concept: a person's request to use another person's agent.
        Contract: in one unit of work, stages a pending consent request with its card in the room and a
        notification to the agent's owner, and returns the request's receipt; a person who already has a
        pending request for the agent, room and scope gets that request back. The card, which carries the
        requester's sender email, commits early with the request when the event credential accepts it,
        before the notice is staged, so a failed notice write answers an error with the request and card
        saved; a refused card means no early commit. It checks a signed-in person, then a visible room,
        then locks the agent before the other checks. A consent request changes no held work. It refuses a caller who is not signed in (403), a room that is
        missing, deleted or hidden from the caller (404), a request where the agent is missing, removed or
        has no owner, the room serves a service, the person or the owner is not in the room, the person is
        not a Workspace member or the agent is not in the room (403), and a person who already has access to
        the agent in the room (400). It locks the agent.
        """

    # [DRIVING-PORT]: ConsentPort.pending_agent_access(workspace, room, agents, person)
    def pending_agent_access(self, workspace: str, room: str, agents: Collection[str],
                             person: str | None) -> tuple[set[str], set[str]]:
        """Use case: S1.11.
        Concept: a person's request to use another person's agent.
        Contract: returns the named agents the person has a pending direct request for in the room, and those
        the person has a pending room-scoped request for. Both sets are empty when no agent or no person is
        given. It opens no unit of work.
        """

    def stage_consent_decision(self, workspace: ApprovalWorkspace, request: ApprovalRecord, actor: DecisionActor) -> None:
        """In the caller's unit of work, under Approval's lock, stages the grant for an approved request and
        the decision card in the room. The card commits early when the event credential accepts it. It
        refuses an actor who is not the recorded owner (403), an approval whose ownership or room membership
        has changed since the request (403), and a room-scoped share approved through a request of another
        scope (409); a refused recheck leaves the request pending. It locks the agent for an approved
        request. A rejection stages the card only. The decision card leaves out the sender's email, and no
        consent card replays the original work. When the card is accepted, the decision, any grant and the
        card commit together under the approval lock; when the card is refused it does not commit, and the
        enclosing operation commits.
        """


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
