"""Decide which requests may start and which require a reviewer."""

from dataclasses import dataclass

from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE


KIND = "service_request"
THREAD_KIND = "thread_agent_request"
ISSUE_KIND = "issue_agent_request"


@dataclass(frozen=True)
class RequestReviewer:
    agent_name: str
    display_name: str | None
    email: str
    kind: str = KIND


@dataclass(frozen=True)
class ApprovalCandidate:
    agent_name: str
    display_name: str | None
    reviewer_email: str | None
    owner_email: str | None
    access: str | None


@dataclass(frozen=True)
class RoomApprovalFacts:
    service_room: bool = False
    service_reviewer: RequestReviewer | None = None
    issue_work: bool = False
    candidates: tuple[ApprovalCandidate, ...] = ()


@dataclass(frozen=True)
class RoomApproval:
    targets: tuple[str, ...]
    reviewers: tuple[RequestReviewer, ...] = ()
    denied: tuple[str, ...] = ()


def request_targets(event) -> list[str]:
    if event.type != "workspace.message.posted" or (event.payload or {}).get("message_type", "chat") != "chat":
        return []
    targets = list((event.metadata or {}).get("target_agents") or [])
    return [] if targets == [NO_RESPONSE] else targets


def plan_approval(message: Message, targets: list[str], facts: RoomApprovalFacts) -> RoomApproval:
    if facts.service_room:
        reviewers = (facts.service_reviewer,) if facts.service_reviewer else ()
        return RoomApproval(tuple(targets), reviewers)

    denied = [candidate.agent_name for candidate in facts.candidates if candidate.access == "no"]
    reviewers = []
    for candidate in facts.candidates:
        if candidate.access == "no":
            continue
        if candidate.access == "approval":
            email = candidate.owner_email
            kind = ISSUE_KIND if facts.issue_work else THREAD_KIND
        else:
            email = candidate.reviewer_email
            kind = KIND
        if email:
            reviewers.append(RequestReviewer(candidate.agent_name, candidate.display_name, email, kind))
    return RoomApproval(
        tuple(target for target in targets if target not in denied), tuple(reviewers),
        tuple(name for name in denied if name not in (message.metadata.get("blocked_agents") or ())),
    )
