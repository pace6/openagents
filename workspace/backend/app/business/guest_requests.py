"""Decide held guest requests and prepare the keeper's notice."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
import time
from uuid import uuid4

from app.business.conversations import AppendedMessage, Message, UnitOfWork
from app.business.guest_links import LinkError
from app.business.guest_posting import GuestRequests
from app.business.notifications import NotificationDraft
from app.business.room_messages import RecordedNotice


@dataclass(frozen=True)
class HeldGuestRequest:
    id: str
    workspace: str | None
    room: str | None
    guest_id: str
    message_id: str
    status: str
    created_at: datetime | None
    decided_at: datetime | None


@dataclass(frozen=True)
class GuestRequestDetails:
    guest_name: str | None
    original: Message | None


@dataclass(frozen=True)
class GuestRequestView:
    request: HeldGuestRequest
    guest_name: str
    content: str


@dataclass(frozen=True)
class GuestRequestDecision:
    release: AppendedMessage | None
    view: Callable[[], GuestRequestView]


StageRoomMessage = Callable[[Message, RecordedNotice | None], AppendedMessage | None]


def guest_request_notice(owner: str | None, room: str, name: str, content: str) -> NotificationDraft | None:
    """Tell the signed-in keeper that a guest asked the agent to act."""
    recipient = (owner or "").strip().lower()
    if not recipient:
        return None
    return NotificationDraft(
        source="system:share",
        title=f"{name} is waiting for your approval",
        message=(content or "")[:200],
        priority="high",
        channel_name=room,
        reason="share_request",
        recipient_email=recipient,
        kind="share_request",
    )


class GuestRequestDecisions:
    def __init__(self, work: UnitOfWork, requests: GuestRequests, now: Callable[[], datetime]):
        self.work = work
        self.requests = requests
        self.now = now

    def pending(self, workspace: str, room: str) -> list[GuestRequestView]:
        """Read the room's pending requests in creation order."""
        return [self._view(workspace, request) for request in self.requests.pending(workspace, room)]

    def decide(
        self, workspace: str, room: str, request_id: str, decision: str, decider: str, owner_label: str,
        stage: StageRoomMessage,
    ) -> GuestRequestDecision:
        """Decide a held request once, under its row lock: commit the decision and its receipt notice
        together before trying to release the saved guest message. Approval restages the original guest
        message through the Room guard; a refused release leaves the decision committed. A successful
        release commits the message, then saves its id on the request in a separate commit before
        publishing."""
        if decision not in ("approve", "decline"):
            raise LinkError(400, "decision must be 'approve' or 'decline'")
        self.work.open()
        request = self.requests.lock(request_id)
        if request is None or request.workspace != workspace or request.room != room:
            raise LinkError(404, "Request not found")
        if request.status != "pending":
            raise LinkError(409, f"This request was already {request.status}")

        details = self.requests.details(workspace, request)
        status = "approved" if decision == "approve" else "declined"
        request = replace(request, status=status, decided_at=self.now())
        self.requests.save_decision(request, decider)
        self.work.write()
        stage(_decision_notice(workspace, room, request, owner_label, details.guest_name), RecordedNotice())
        self.work.commit()

        release = None
        draft = _released_message(workspace, request, details) if decision == "approve" else None
        if draft is not None:
            self.work.open()
            release = stage(draft, None)
            if release is not None:
                self.work.write()
                self.work.commit()
                self.work.open()
                self.requests.save_release(request.id, release.message.id)
                self.work.write()
                self.work.commit()

        return GuestRequestDecision(release, lambda: self._view(workspace, request))

    def _view(self, workspace: str, request: HeldGuestRequest) -> GuestRequestView:
        details = self.requests.details(workspace, request)
        payload = details.original.payload if details.original is not None else None
        name = details.guest_name if details.guest_name is not None else "Guest"
        return GuestRequestView(request, name, (payload or {}).get("content") or "")


def _decision_notice(workspace, room, request, owner_label, guest_name):
    guest_name = guest_name if guest_name is not None else "the guest"
    return Message(
        str(uuid4()), workspace, "workspace.message.posted", "system:share", f"channel/{room}",
        int(time.time() * 1000),
        {"content": f"{owner_label} {request.status} {guest_name}'s request.",
         "message_type": "notice", "sender_name": "OpenAgents"},
        {"target_agents": ["__no_response__"], "share_request_update": {
            "id": request.id, "messageId": request.message_id, "status": request.status,
        }},
        "channel",
    )


def _released_message(workspace, request, details):
    original = details.original
    if original is None or details.guest_name is None:
        return None
    metadata = {key: value for key, value in (original.metadata or {}).items()
                if key in ("sender_email", "guest", "guest_link_id")}
    metadata["share_released_from"] = original.id
    metadata["share_request"] = {"id": request.id, "status": "approved"}
    return Message(
        str(uuid4()), workspace, "workspace.message.posted", original.source, original.target,
        int(time.time() * 1000), dict(original.payload or {}), metadata, "channel",
    )
