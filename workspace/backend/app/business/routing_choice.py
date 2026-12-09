"""Choose an agent for a message whose sender was asked which agent should answer it."""

from copy import deepcopy
from dataclasses import dataclass
from typing import Protocol

from app.business.access import Principal
from app.business.conversations import AppendedMessage, Message, UnitOfWork
from app.business.room_completion import bounded
from app.business.room_messages import RoomMessageStaging, RoomPostMessage, RoutingAssignment
from app.business.sharing import RoomRequests
from app.business.shared_facts import Access, Agents, Messages, Room, Rooms


NO_RESPONSE = "__no_response__"
SENDER_ONLY = "Only the message sender can choose an agent"
UNAVAILABLE = "This agent is no longer available to you in this thread"


class RefusalKind:
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"


class RoutingChoiceRefused(Exception):
    def __init__(self, kind: str, reason: str):
        super().__init__(reason)
        self.kind = kind
        self.reason = reason


@dataclass(frozen=True)
class ChoiceRequest:
    workspace: str
    person: str
    message_id: str
    agent: str | None
    reclassify: bool = False


class RoutingChoiceFacts(Protocol):
    def in_room(self, room: Room, agent: str) -> bool: ...

    def latest_human_message(self, target: str) -> Message | None: ...

    def may_post(self) -> bool:
        """Whether the signed-in person's credentials may post in the workspace."""

    def save_choice(self, original: Message, choice: dict) -> None: ...

    def draft(self, source: str, target: str, visibility: str, payload: dict, metadata: dict) -> RoomPostMessage: ...


class RoomActivity(Protocol):
    def workflow(self, room: Room) -> object | None:
        """The room's running workflow, if any."""

    def stopped(self, room: Room) -> bool: ...


class RoutingChoiceDelivery(Protocol):
    def dismissed(self, original: Message) -> None: ...

    def assigned(self, posted: AppendedMessage) -> None: ...


class RoutingChoicePort(Protocol):
    async def resolve(self, request: ChoiceRequest, viewer: Principal) -> dict: ...


def _refuse(kind: str, reason: str):
    raise RoutingChoiceRefused(kind, reason)


def reclassified_choice(original: Message | None, choice, request: ChoiceRequest) -> dict | None:
    """The sender re-asks for an agent on a message no agent was asked to answer.

    The requester is the signed-in person, never anything stored with the message.
    """
    if not original or original.source.lower() != f"human:{request.person}":
        _refuse(RefusalKind.FORBIDDEN, SENDER_ONLY)
    metadata = original.metadata or {}
    if (not original.target.startswith("channel/") or metadata.get("recalled")
            or metadata.get("routing_assignment") or metadata.get("approval_id") or metadata.get("approval")
            or (original.payload or {}).get("message_type", "chat") != "chat"):
        _refuse(RefusalKind.CONFLICT, "This message cannot be reassigned")
    # A retry of the same assignment keeps its answer.
    if isinstance(choice, dict) and choice.get("status") == "assigned":
        return choice
    if metadata.get("target_agents") != [NO_RESPONSE] or not request.agent:
        _refuse(RefusalKind.CONFLICT, "Only human-directed messages can be reassigned")
    return {"status": "pending", "requester_email": request.person, "candidates": [request.agent]}


def copy_payload(original: Message, choice: dict, root: Message | None) -> dict:
    """What the chosen agent is asked: the message itself, or the request a continuation carries on."""
    if not choice.get("continuation"):
        return deepcopy(original.payload or {})
    return {"content": "Continue this request: " + bounded((root.payload or {}).get("content"))
            + "\nNext task: " + str(choice.get("task") or "Determine and complete the remaining work.")
            + "\nLatest agent result (context):\n" + bounded((original.payload or {}).get("content"))}


class RoutingChoice:
    def __init__(self, work: UnitOfWork, facts: RoutingChoiceFacts, requests: RoomRequests,
                 activity: RoomActivity, posts: RoomMessageStaging, delivery: RoutingChoiceDelivery,
                 rooms: Rooms, agents: Agents, messages: Messages, access: Access):
        self.work = work
        self.facts = facts
        self.requests = requests
        self.activity = activity
        self.posts = posts
        self.delivery = delivery
        self.rooms = rooms
        self.agents = agents
        self.messages = messages
        self.access = access

    async def resolve(self, request: ChoiceRequest, viewer: Principal) -> dict:
        """Assign the chosen agent once, or dismiss the choice; only its sender may."""
        self.work.open()
        try:
            return await self._resolve(request, viewer)
        except Exception:
            self.work.rollback()
            raise

    async def _resolve(self, request: ChoiceRequest, viewer: Principal) -> dict:
        facts = self.facts
        original = self.messages.get(request.message_id)
        if original is not None and original.type == "workspace.message.posted":
            original = self.messages.get(request.message_id, lock=True)
        else:
            original = None
        choice = ((original.metadata or {}) if original else {}).get("routing_choice")
        if request.reclassify:
            choice = reclassified_choice(original, choice, request)
        if not isinstance(choice, dict) or not original.target.startswith("channel/"):
            _refuse(RefusalKind.NOT_FOUND, "Assignment request not found")
        if request.person != str(choice.get("requester_email", "")).lower():
            _refuse(RefusalKind.FORBIDDEN, SENDER_ONLY)
        room = self.rooms.room(original.target[len("channel/"):])
        if room is None or room.status != "active" or not self.access.can_view_room(viewer, room):
            _refuse(RefusalKind.FORBIDDEN, "No access to this thread")
        if choice.get("status") != "pending":
            self.work.commit()
            return choice
        updated = dict(choice)
        if request.agent is None:
            updated["status"] = "dismissed"
            facts.save_choice(original, updated)
            self.work.write()
            self.work.commit()
            self.delivery.dismissed(original)
            return updated
        self._check_agent(request, choice, room)
        if self.activity.workflow(room) is not None:
            _refuse(RefusalKind.CONFLICT, "A workflow is now running in this thread")
        root = None
        if choice.get("continuation"):
            root = facts.latest_human_message(original.target)
            if not root or root.id != choice.get("root_id") or self.activity.stopped(room):
                _refuse(RefusalKind.CONFLICT, "This request was stopped or superseded by a newer message")
        payload = copy_payload(original, choice, root)
        payload.update({"sender_email": request.person, "sender_id": request.person, "message_type": "chat"})
        copy = facts.draft(f"human:{request.person}", original.target, original.visibility or "channel", payload, {
            "routing_assignment": {"message_id": original.id, "agent": request.agent, "thread_id": room.id},
            "acting_for": request.person,
        })
        updated.update(status="assigned", agent=request.agent, assignment_event_id=copy.id)
        facts.save_choice(original, updated)
        if not facts.may_post():
            _refuse(RefusalKind.FORBIDDEN, "rejected by guard")
        posted = await self.posts.stage_message(copy, RoutingAssignment((request.agent,)))
        self.work.write()
        self.work.commit()
        self.delivery.assigned(posted)
        return updated

    def _check_agent(self, request: ChoiceRequest, choice: dict, room: Room) -> None:
        """The chosen agent must still be one the sender may ask in this room."""
        agent = self.agents.agent(request.agent)
        if (request.agent not in choice.get("candidates", []) or not agent or agent.status == "removed"
                or (request.reclassify and agent.status != "online")
                or not self.facts.in_room(room, request.agent)
                or self.requests.room_request_access(request.workspace, room, agent, request.person) == "no"):
            _refuse(RefusalKind.FORBIDDEN, UNAVAILABLE)
