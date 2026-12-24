"""Approval use cases and the ports they use in the caller's transaction."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Protocol, TypedDict

from app.business.access import (
    ApprovalCaller, DecisionActor, LockedDecisionAccess, SharedEventAccess, WorkspaceCredentials, authorized_message,
)
from app.business.approval_cards import (
    STATUS_APPROVED, STATUS_EXPIRED, STATUS_PENDING, STATUS_REJECTED, kind_class, notification_copy,
    request_text, resolution_text, serialize,
)
from app.business.approval_policy import (
    DEFAULT_ASK_KINDS, KINDS, POLICIES, POLICY_ADMIN, POLICY_ALLOW, POLICY_ANY, POLICY_BLOCK, POLICY_OWNER,
    REQUIRED_MIN_ROLE, RISKS, WORKSPACE_SCOPE, ActionKind, ApprovalRefused, PolicyRule, can_resolve,
    effective_rules, evaluate_policy, normalize_email, role_can_resolve, validate_rules,
)
from app.business.conversations import Message, UnitOfWork
from app.business.notifications import NotificationDraft, NotificationStaging


class SpecialApprovalKind(StrEnum):
    AGENT_CONSENT = "agent_sharing_request"
    THREAD_CONSENT = "thread_agent_access_request"
    PUBLIC_SHARE = "public_share_request"


class HeldApprovalKind(StrEnum):
    SERVICE_REQUEST = "service_request"
    ROOM_REQUEST = "thread_agent_request"
    ISSUE_REQUEST = "issue_agent_request"


HELD_WORK = tuple(HeldApprovalKind)
CONSENT = (SpecialApprovalKind.AGENT_CONSENT, SpecialApprovalKind.THREAD_CONSENT)


class DecisionKind(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


@dataclass(frozen=True)
class ApprovalDecision:
    kind: DecisionKind
    note: str | None


class ApprovalAppendRefused(RuntimeError):
    """The ordinary decision could not stage its pinned message."""


@dataclass(frozen=True)
class ActionApproval:
    room: str
    agent: str
    kind: ActionKind
    action: str
    details: str | None = None
    risk: str | None = None
    assignee_email: str | None = None
    requester_email: str | None = None
    include_owner_on_receipt: bool = True


@dataclass(frozen=True)
class HeldApprovalDraft:
    room: str
    agent: str
    kind: HeldApprovalKind
    action: str
    details: str
    assignee: str
    requirements: dict

    def __post_init__(self):
        if not isinstance(self.kind, HeldApprovalKind):
            raise ValueError("Only held work can be staged as a held approval")


@dataclass(frozen=True)
class ApprovalQuery:
    status: str | None
    room: str | None
    kind: str | None
    assignee: str | None
    limit: int


@dataclass(frozen=True)
class ApprovalMessage:
    source: str
    room: str
    payload: dict
    approval_id: str
    targets: tuple[str, ...] = ()


class ApprovalWorkspace(Protocol):
    id: str


class ApprovalRecord(Protocol):
    id: str
    workspace_id: str
    channel_name: str
    requested_by: str
    kind: str
    action: str
    details: str | None
    risk: str | None
    required_role: str
    assignee_email: str | None
    policy_requirements: dict | None
    status: str
    resolved_by: str | None
    resolved_by_role: str | None
    note: str | None
    resolution_event_id: str | None
    request_event_id: str | None
    created_at: datetime | None
    resolved_at: datetime | None
    expires_at: datetime | None


class TaskSubject(Protocol):
    status: str


class ApprovalWrite(TypedDict, total=False):
    status: str
    resolved_by: str
    resolved_by_role: str | None
    resolved_at: datetime
    note: str | None
    request_event_id: str
    resolution_event_id: str
    policy_requirements: dict


@dataclass(frozen=True)
class DecisionReceipt:
    approval: dict
    wake: Message | None


class Approvals(Protocol):
    # [DRIVEN-PORT]: Approvals.get(workspace, approval_id, requesting_agent)
    def get(self, workspace: str, approval_id: str, requesting_agent: str | None = None) -> ApprovalRecord | None:
        """Concept: approval requests and their projections.
        Contract: returns the Workspace's request with that id, or None. With `requesting_agent` it reads by
        id alone, in any Workspace; the operation checks the Workspace and the agent. No lock.
        Not guaranteed: that the read excludes a simultaneous change, or that an event exists for the request.
        """

    # [DRIVEN-PORT]: Approvals.lock(workspace, approval_id)
    def lock(self, workspace: str, approval_id: str) -> ApprovalRecord | None:
        """Concept: approval requests and their projections.
        Contract: returns the Workspace's request under its row lock, held through the decision until the
        unit of work ends, or None.
        """

    # [DRIVEN-PORT]: Approvals.page(workspace, query)
    def page(self, workspace: str, query: ApprovalQuery) -> Sequence[ApprovalRecord]:
        """Concept: approval requests and their projections.
        Contract: returns the Workspace's requests that match the query's status, room, kind and assignee,
        newest first, up to its limit. No lock.
        Not guaranteed: that the read excludes a simultaneous change.
        """

    # [DRIVEN-PORT]: Approvals.pending_by_agent(workspace)
    def pending_by_agent(self, workspace: str) -> dict[str, int]:
        """Concept: approval requests and their projections.
        Contract: returns the count of the Workspace's pending requests by requesting agent.
        """

    # [DRIVEN-PORT]: Approvals.due(cutoff)
    def due(self, cutoff: datetime) -> Sequence[ApprovalRecord]:
        """Concept: approval requests and their projections.
        Contract: returns the pending requests, of every Workspace, whose deadline is at or before the
        cutoff, without the decision lock.
        Not guaranteed: that the read excludes a simultaneous decision.
        """

    # [DRIVEN-PORT]: Approvals.discussion(workspace, rooms)
    def discussion(self, workspace: str, rooms: Sequence[str]) -> Sequence[ApprovalRecord]:
        """Concept: approval requests and their projections.
        Contract: returns the issue-request approvals of the Workspace in the given rooms, whatever their
        status. The caller passes the linked rooms the reader may see.
        """

    # [DRIVEN-PORT]: Approvals.in_rooms(workspace, rooms)
    def in_rooms(self, workspace: str, rooms: Sequence[str]) -> Sequence[ApprovalRecord]:
        """Concept: approval requests and their projections.
        Contract: returns the pending approvals of the Workspace in the given rooms, for rooms being retired.
        """

    # [DRIVEN-PORT]: Approvals.statuses(workspace, ids)
    def statuses(self, workspace: str, ids: Sequence[str]) -> dict[str, str]:
        """Concept: approval requests and their projections.
        Contract: returns the current status of each of the Workspace's requests among the given ids.
        """


class ApprovalPolicies(Protocol):
    # [DRIVEN-PORT]: ApprovalPolicies.read(workspace, scope)
    def read(self, workspace: str, scope: str) -> "SavedPolicy | None":
        """Concept: saved rules at a Workspace or room scope.
        Contract: returns the raw saved policy of the scope, or None.
        Not guaranteed: that every action has a saved rule or that a condition applies.
        """

    # [DRIVEN-PORT]: ApprovalPolicies.replace(workspace, scope, rules, editor)
    def replace(self, workspace: str, scope: str, rules: list, editor: str) -> "SavedPolicy":
        """Concept: saved rules at a Workspace or room scope.
        Contract: stages the validated replacement of the scope's rules in the caller's unit of work, with
        the updater and the updated time, creating the policy when the scope has none, flushes it and
        returns it.
        """


class SavedPolicy(Protocol):
    rules: list


class ApprovalAccess(SharedEventAccess, Protocol):
    # [DRIVEN-PORT]: ApprovalAccess.agent_owner(workspace, agent)
    def agent_owner(self, workspace: str, agent: str) -> str | None:
        """Concept: approval authority facts.
        Contract: returns the email of the agent's owner in the Workspace, or None. Approval, consent and
        artifact publication share this owner lookup.
        """

    # [DRIVEN-PORT]: ApprovalAccess.owners(workspace)
    def owners(self, workspace: str) -> dict[str, str | None]:
        """Concept: approval authority facts.
        Contract: returns the owner email of every agent of the Workspace, by agent name.
        """

    # [DRIVEN-PORT]: ApprovalAccess.reviewers(workspace)
    def reviewers(self, workspace: str) -> Sequence[tuple[str, str]]:
        """Concept: approval authority facts.
        Contract: returns the email and role of every person with a membership record in the Workspace.
        Not guaranteed: that a role authorizes a particular decision.
        """

    # [DRIVEN-PORT]: ApprovalAccess.reviewer_role(workspace, email)
    def reviewer_role(self, workspace: str, email: str | None) -> str | None:
        """Concept: approval authority facts.
        Contract: returns the person's role from their membership record in the Workspace, or None.
        Not guaranteed: that the role authorizes a particular decision.
        """

    # [DRIVEN-PORT]: ApprovalAccess.policy_editor(caller)
    def policy_editor(self, caller: WorkspaceCredentials) -> str:
        """Concept: approval authority facts.
        Contract: returns the email of the signed-in person, refreshing their profile on the same
        transaction after rule validation, or "token" when no person is signed in. Sharing/Workspace moves
        this identity rule.
        """


class ApprovalApplicability(Protocol):
    # [DRIVEN-PORT]: ApprovalApplicability.match(conditions, action, details)
    def match(self, conditions: list, action: str, details: str | None) -> dict:
        """Concept: whether a saved condition applies to the proposed action.
        Contract: asks the model to classify each condition as match, no_match or uncertain for the action
        and returns the classification by condition id. The model classifies only applicability; the
        operation combines the results with the policy. It returns an empty result when no model is
        configured, the call fails or the answer cannot be read.
        Not guaranteed: an answer from an unavailable model, or a permission decision.
        """


class ApprovalSubjects(Protocol):
    # [DRIVEN-PORT]: ApprovalSubjects.workspace(workspace)
    def workspace(self, workspace: str) -> ApprovalWorkspace | None:
        """Concept: approval subjects and committed delivery input.
        Contract: returns the Workspace with that id, or None.
        """

    # [DRIVEN-PORT]: ApprovalSubjects.task(workspace, room)
    def task(self, workspace: str, room: str) -> TaskSubject | None:
        """Concept: approval subjects and committed delivery input.
        Contract: returns the board task linked to the room, or None.
        Not guaranteed: a linked task.
        """

    # [DRIVEN-PORT]: ApprovalSubjects.park(task)
    def park(self, task: TaskSubject) -> None:
        """Concept: approval subjects and committed delivery input.
        Contract: stages the task as waiting for input, in the unit of work. This task staging bridge is
        replaced by the Tasks port.
        """

    # [DRIVEN-PORT]: ApprovalSubjects.unpark(task)
    def unpark(self, task: TaskSubject) -> None:
        """Concept: approval subjects and committed delivery input.
        Contract: stages the task as in progress, in the unit of work. This task staging bridge is replaced
        by the Tasks port.
        """

    # [DRIVEN-PORT]: ApprovalSubjects.decision_delivery(approval, hosted_only)
    def decision_delivery(self, approval: ApprovalRecord, hosted_only: bool) -> Message | None:
        """Concept: approval subjects and committed delivery input.
        Contract: reads the saved resolution message after the decision commits and returns it, or None when
        it is not found. With `hosted_only` it returns None unless the requesting agent has an active hosted
        configuration and the approval names a resolution message.
        Not guaranteed: a resolution event, or a running hosted agent.
        """


class HeldApprovalStaging(Protocol):
    # [DRIVEN-PORT]: HeldApprovalStaging.create_held(workspace, draft)
    def create_held(self, workspace: str, draft: HeldApprovalDraft) -> ApprovalRecord:
        """Concept: a held-work approval request, and changes to a loaded approval.
        Contract: stages and flushes a pending request with no deadline for held work, with its room, agent,
        kind, action, details, reviewer and requirements, and returns it. Room, DM and deferred routing call
        it to stage the request on their own session and then stage its card and notification in that same
        transaction. The caller owns commit and rollback.
        Not guaranteed: a commit or automatic retries.
        """

    # [DRIVEN-PORT]: HeldApprovalStaging.update(approval, change)
    def update(self, approval: ApprovalRecord, change: ApprovalWrite) -> None:
        """Concept: a held-work approval request, and changes to a loaded approval.
        Contract: sets the named fields on a loaded approval in the unit of work, without flushing. The
        caller owns commit and rollback.
        Not guaranteed: a commit.
        """


class ApprovalStaging(HeldApprovalStaging, Protocol):
    # [DRIVEN-PORT]: ApprovalStaging.create(workspace, request, values)
    def create(self, workspace: str, request: ActionApproval, values: dict) -> ApprovalRecord:
        """Concept: approval writes.
        Contract: stages and flushes the request for an agent's action with the values the operation chose,
        and returns it. The caller owns commit and rollback.
        Not guaranteed: a commit or automatic retries.
        """

    # [DRIVEN-PORT]: ApprovalStaging.flush()
    def flush(self) -> None:
        """Concept: approval writes.
        Contract: flushes the staged writes without committing.
        """


@dataclass(frozen=True)
class PublicArtifactApprovalDraft:
    room: str
    agent: str
    action: str
    details: str
    requirements: dict


@dataclass(frozen=True)
class PublicArtifactApproval:
    id: str
    workspace_id: str
    channel_name: str
    requested_by: str
    kind: str
    action: str
    details: str | None
    risk: str | None
    required_role: str
    assignee_email: str | None
    policy_requirements: dict | None
    status: str
    resolved_by: str | None
    resolved_by_role: str | None
    note: str | None
    resolution_event_id: str | None
    request_event_id: str | None
    created_at: datetime | None
    resolved_at: datetime | None
    expires_at: datetime | None


class PublicArtifactApprovalStaging(Protocol):
    # [DRIVEN-PORT]: PublicArtifactApprovalStaging.pending(workspace, room, artifact_id)
    def pending(self, workspace: str, room: str, artifact_id: str) -> PublicArtifactApproval | None:
        """Concept: public-artifact approval requests.
        Contract: returns the pending public-share request of the Workspace for that room and artifact id, as
        a typed approval value, or None.
        """

    # [DRIVEN-PORT]: PublicArtifactApprovalStaging.stage_request(workspace, draft)
    def stage_request(self, workspace: str, draft: PublicArtifactApprovalDraft) -> PublicArtifactApproval:
        """Concept: public-artifact approval requests.
        Contract: stages and flushes a pending public-share request with the draft's requirements, and
        returns it as a typed approval value.
        Not guaranteed: policy applicability, a request deadline or a separate commit.
        """

    # [DRIVEN-PORT]: PublicArtifactApprovalStaging.agent_owner(workspace, agent)
    def agent_owner(self, workspace: str, agent: str) -> str | None:
        """Concept: public-artifact approval requests.
        Contract: returns the email of the agent's owner in the Workspace, by Approval's owner lookup, or None.
        """

    # [DRIVEN-PORT]: PublicArtifactApprovalStaging.receipt(approval)
    def receipt(self, approval: PublicArtifactApproval) -> dict:
        """Concept: public-artifact approval requests.
        Contract: returns the receipt of the approval loaded in this unit of work, with its agent owner.
        """

    # [DRIVEN-PORT]: PublicArtifactApprovalStaging.stage_change(approval, change)
    def stage_change(self, approval: PublicArtifactApproval, change: ApprovalWrite) -> None:
        """Concept: public-artifact approval requests.
        Contract: updates the approval loaded in this unit of work with the request or decision message id
        or the decision note.
        Not guaranteed: a separate commit for a decision.
        """

    # [DRIVEN-PORT]: PublicArtifactApprovalStaging.flush()
    def flush(self) -> None:
        """Concept: public-artifact approval requests.
        Contract: flushes the staged writes; notices and other pending writes stay in the caller's
        transaction.
        """


def held_approval_draft(room, reviewer, details, trigger_id, snapshot) -> HeldApprovalDraft:
    kind = HeldApprovalKind(reviewer.kind)
    return HeldApprovalDraft(room, reviewer.agent_name, kind,
                             f"Start a task with {reviewer.display_name or reviewer.agent_name}",
                             details, reviewer.email, {
                                 "members": [reviewer.email], "approved_by": [], "role_required": None,
                                 "role_approved": False, "service_trigger": snapshot, "trigger_event_id": trigger_id,
                                 "agent_owner": reviewer.email if kind in (
                                     HeldApprovalKind.ROOM_REQUEST, HeldApprovalKind.ISSUE_REQUEST) else None,
                             })


@dataclass(frozen=True)
class IssueApprovalEntry:
    id: str
    action: str
    created_at: datetime | None
    approval: dict


class IssueApprovalStaging(Protocol):
    def discussion_approvals(self, workspace: str, rooms: Sequence[str]) -> Sequence[ApprovalRecord]:
        """Returns the issue-request approvals of the Workspace in the given rooms, whatever their status,
        read in the caller's unit of work. No lock.
        """

    def discussion_receipt(self, approval: ApprovalRecord) -> IssueApprovalEntry:
        """Reads the approval's agent owner and returns its receipt with its id, action and creation time.
        Issues calls it after its other discussion reads, so the owner is read at that later point and
        separately from the roster Issues holds.
        """

    def expire_room_approvals(self, workspace: str, rooms: Sequence[str], when: datetime) -> None:
        """Silently marks the pending approvals in the given rooms expired at `when`, by the system. The
        writes join the caller's unit of work; the caller owns commit and rollback. It gives no commit, card
        or notification.
        """


class ApprovalWithdrawalStaging(Protocol):
    def find_held_cards(self, workspace: str, room: str, message_id: str) -> tuple[tuple[str, str], ...]:
        """Returns the request id and the card's message id of each waiting request that holds this message's
        work back from an agent, read in the caller's unit of work. No lock: `end_request` checks again.
        """

    def end_request(self, workspace: str, approval_id: str, card_id: str) -> None:
        """Ends the waiting request whose card is the message `card_id`, as expired by the system, and tells
        its agent in the room without repeating the request. It takes the decision lock, so a decision made at
        the same moment either counts or is refused. A request already decided, or whose card is another
        message, is left as it is. The writes join the caller's unit of work; the caller owns commit and
        rollback. It does not ensure that the room accepts the notice, and wakes no hosted agent.
        """


class ApprovalMessages(Protocol):
    # [DRIVEN-PORT]: ApprovalMessages.prepare(workspace, draft)
    def prepare(self, workspace: ApprovalWorkspace, draft: ApprovalMessage) -> Message:
        """Concept: approval card, decision and expiry messages.
        Contract: prepares a room message with its id, source, destination and targets; a draft with no
        target addresses no agent.
        """

    # [DRIVEN-PORT]: ApprovalMessages.stage(workspace, message, *, pinned)
    async def stage(self, workspace: ApprovalWorkspace, message: Message, *, pinned: str | None) -> bool:
        """Concept: approval card, decision and expiry messages.
        Contract: stages the message through Room in the caller's transaction, preserving an ordinary
        decision's pinned target, and returns True. When Room rejects it, it returns False for an unpinned
        message and raises the rejection for a pinned one.
        Not guaranteed: that Room accepts a stage or that a recipient acts.
        """

    # [DRIVEN-PORT]: ApprovalMessages.refused(workspace)
    def refused(self, workspace: ApprovalWorkspace) -> None:
        """Concept: approval card, decision and expiry messages.
        Contract: logs an event credential refusal. The caller decides whether an unpinned refusal continues
        or a pinned refusal aborts.
        """


class ApprovalDecisionBridges(Protocol):
    def artifact(self, workspace: ApprovalWorkspace, approval: ApprovalRecord, actor: DecisionActor) -> None:
        """Calls Sharing's `PublicShareDecisionStaging.stage_public_share_decision` for a public artifact
        decision, under the existing approval lock and in the same session, with autoflush disabled.
        Approved publication writes objects before it flushes the old link's revocation. It does not ensure
        an outside storage rollback or the delivery of the resulting message.
        """

    def consent(self, workspace: ApprovalWorkspace, approval: ApprovalRecord, actor: DecisionActor) -> None:
        """Calls Sharing for a consent decision, under the existing approval lock and in the same session.
        It does not ensure the delivery of the resulting message.
        """

    def held_work(self, workspace: ApprovalWorkspace, approval: ApprovalRecord, actor: DecisionActor) -> None:
        """Calls Sharing for a held-work decision, under the existing approval lock and in the same session.
        It does not ensure the delivery of the resulting message.
        """


class ApprovalExpiryPort(Protocol):
    def expire_approvals(self, cutoff: datetime | None = None, *, tell_agents: bool = True) -> list[str]:
        """In one unit of work, marks the pending requests due at the cutoff (now when not given) as expired
        and, with `tell_agents`, stages a notice to each requesting agent in its room. It returns the expired
        ids. It takes no lock and flushes the whole batch before the first notice. Each notice reads its
        Workspace and stages only when the Workspace's event credential is accepted, committing the batch
        with it; a missing Workspace or a refused credential leaves that expiry without a notice. A final
        commit saves the rest. An expiry records no resolution message, wakes no hosted agent and leaves a
        parked task parked. The due pass's job runner starts it.
        """


class ApprovalPort(ApprovalExpiryPort, Protocol):
    # [DRIVING-PORT]: ApprovalPort.request_approval(workspace, request)
    def request_approval(self, workspace: ApprovalWorkspace | str, request: ActionApproval) -> dict:
        """Use case: E2.1.
        Concept: an agent's request for approval of an action.
        Contract: in one unit of work, evaluates the effective policy, stages the request with its card in
        the room and returns its receipt. A request the policy allows or blocks is resolved at once; a
        pending one gets a deadline, parks the room's task and notifies its reviewers. The policy applies
        saved rules, named reviewers, the owning person and the fallback for uncovered kinds: a saved block
        never becomes an allow or an owner exception; an owned agent acting for a named person other than
        its owner can require the owner's decision in place of a saved allow or named reviewers; uncovered
        repository reads are allowed, and other uncovered kinds ask the owner when there is one, else need
        an admin. The model classifies only whether a custom condition applies, before any write; only
        `no_match` removes a safeguard. The record is flushed and its card staged, committing at once when
        an unpinned card is accepted; then the task is parked, the notifications staged and the rest
        committed. A refused unpinned card can leave the request without its card; a failure after the
        card's commit leaves both saved. The REST entry refuses, in order, a missing Workspace (404), bad
        credentials (401), then an unsupported kind, a blank action or a blank room (400); a bot tool
        derives the requester from its signed room context and refuses a direct chat, an unknown kind or a
        blank action in that order.
        """

    # [DRIVING-PORT]: ApprovalPort.read_approval(workspace, approval_id, requesting_agent)
    def read_approval(self, workspace: str, approval_id: str, requesting_agent: str | None = None) -> dict:
        """Use case: E2.2.
        Concept: an approval request.
        Contract: returns the request's receipt. It refuses with 404 a request that is missing, belongs to
        another Workspace or, with `requesting_agent`, was requested by another agent. It opens no unit of
        work.
        """

    # [DRIVING-PORT]: ApprovalPort.list_approvals(workspace, query)
    def list_approvals(self, workspace: str, query: ApprovalQuery) -> dict:
        """Use case: E2.3.
        Concept: the approval requests of a Workspace.
        Contract: returns the page of requests matching the query, each with its agent's owner, and the
        pending count by agent for the whole Workspace. Listing `assignee=me` needs a signed-in caller. It
        checks no room. It opens no unit of work.
        """

    # [DRIVING-PORT]: ApprovalPort.read_policy(workspace, scope)
    def read_policy(self, workspace: str, scope: str) -> dict:
        """Use case: E2.4.
        Concept: the approval policy of a Workspace or a room.
        Contract: returns the effective rules of the scope with the saved Workspace rules and room rules. A
        room's legacy rule replaces the Workspace's legacy rule of the same kind; custom conditions add up.
        It opens no unit of work.
        """

    # [DRIVING-PORT]: ApprovalPort.replace_policy(workspace, scope, rules, caller)
    def replace_policy(self, workspace: ApprovalWorkspace | None, scope: str, rules: list[PolicyRule],
                       caller: WorkspaceCredentials) -> dict:
        """Use case: E2.5.
        Concept: the approval policy of a Workspace or a room.
        Contract: in one unit of work, validates the rules and their reviewers, replaces the scope's policy
        and returns the saved and effective rules. It refuses, in order, a missing Workspace (404), a caller
        without the admin role (403), and invalid rules (400): too many rules, duplicate ids, malformed
        conditions or unknown kinds, invalid named member requirements, stray approver emails and
        unsupported policies, in the request's order.
        """

    # [DRIVING-PORT]: ApprovalPort.decide_approval(workspace, approval_id, caller, decision)
    def decide_approval(self, workspace: ApprovalWorkspace, approval_id: str, caller: ApprovalCaller,
                        decision: ApprovalDecision) -> DecisionReceipt:
        """Use case: E2.6.
        Concept: an approver's decision on a pending request.
        Contract: in one unit of work, locks the request, checks it is pending and that the caller may
        decide it, and applies the decision: a partial vote when more reviewers are required, otherwise the
        resolution with its message in the room, or the decision of the feature the request belongs to
        (public share, consent, held work). It returns the saved request and, when the decision calls for
        one, the message that wakes the agent. It refuses a missing request (404), then one already
        resolved (400), and a caller who may not decide it (403, with distinct no-actor, named-reviewer,
        assignee and role refusals). The reviewer's profile is read and refreshed after the lock; the role
        is the one the entry's access check cached; on a legacy Workspace that does not require sign-in the
        matching shared credential can act. An owner-only request admits only the named owner; one with
        named reviewers a current member or higher who has not voted and is a named reviewer or fills an
        unmet role requirement; otherwise the minimum role. An assignee must meet the role, and only an
        admin or owner meeting it may replace one. A rejection resolves at once; an approval records its
        vote and stays pending until every named and role requirement is met, a saved partial card
        committing the vote and card early, with no wake and no resumed task. A terminal ordinary decision
        flushes the resolution, stages its chat, restores a parked linked task to In progress and commits
        once; a failed pinned append or task write aborts it. After an approval's commit the entry may
        submit a hosted wake; a rejection submits none.
        """


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _expiry(when: datetime) -> ApprovalWrite:
    return {"status": STATUS_EXPIRED, "resolved_by": "system", "resolved_at": when}


class IssueApprovalRecords:
    def __init__(self, approvals: Approvals, staging: ApprovalStaging, access: ApprovalAccess):
        self.approvals = approvals
        self.staging = staging
        self.access = access

    def discussion_approvals(self, workspace, rooms):
        return self.approvals.discussion(workspace, rooms)

    def discussion_receipt(self, approval):
        owner = self.access.agent_owner(approval.workspace_id, approval.requested_by)
        return IssueApprovalEntry(approval.id, approval.action, approval.created_at, serialize(approval, owner_email=owner))

    def expire_room_approvals(self, workspace, rooms, when):
        for approval in self.approvals.in_rooms(workspace, rooms):
            self.staging.update(approval, _expiry(when))


class ApprovalWithdrawals:
    def __init__(self, approvals: Approvals, staging: ApprovalStaging, subjects: ApprovalSubjects,
                 access: ApprovalAccess, messages: ApprovalMessages):
        self.approvals = approvals
        self.staging = staging
        self.subjects = subjects
        self.access = access
        self.messages = messages

    def find_held_cards(self, workspace, room, message_id):
        return tuple((row.id, row.request_event_id) for row in self.approvals.in_rooms(workspace, (room,))
                     if row.kind in HELD_WORK and row.request_event_id
                     and (row.policy_requirements or {}).get("trigger_event_id") == message_id)

    def end_request(self, workspace, approval_id, card_id):
        row = self.approvals.lock(workspace, approval_id)
        if row is None or row.request_event_id != card_id or row.status != STATUS_PENDING:
            return
        self.staging.update(row, _expiry(_now()))
        self.staging.flush()
        home = self.subjects.workspace(workspace)
        if home is not None:
            self.tell_room(home, row)

    def tell_room(self, home, row):
        """Says in the room that the request ended, in none of its words: the card was deleted with them. The
        bot that asked is woken as for a decision. Held work names the bot it was kept from, which never saw
        the request, so nobody is woken for it."""
        asked = None if row.kind in HELD_WORK else row.requested_by
        content = (f"@{asked} ⌛ Not approved: your owner deleted this request, so do not do it." if asked
                   else "⌛ Not approved: the request was deleted, so this work will not start.")
        notice = self.messages.prepare(home, ApprovalMessage("system:approvals", row.channel_name, {
            "content": content, "message_type": "chat", "mentions": [asked] if asked else [],
            "approval": {**serialize(row), "action": "", "details": None, "note": None, "policy_requirements": None},
        }, row.id, (asked,) if asked else ()))
        allowed = authorized_message(notice, self.access.message_credential(home))
        if allowed is None:
            self.messages.refused(home)
            return
        asyncio.run(self.messages.stage(home, allowed, pinned=asked))


class ApprovalOperations:
    def __init__(self, work: UnitOfWork, approvals: Approvals, policies: ApprovalPolicies, access: ApprovalAccess,
                 applicability: ApprovalApplicability, subjects: ApprovalSubjects, staging: ApprovalStaging,
                 messages: ApprovalMessages, notifications: NotificationStaging, bridges: ApprovalDecisionBridges,
                 ttl_hours: int, *, workspace_access: LockedDecisionAccess):
        self.work = work
        self.approvals = approvals
        self.policies = policies
        self.access = access
        self.workspace_access = workspace_access
        self.applicability = applicability
        self.subjects = subjects
        self.staging = staging
        self.messages = messages
        self.notifications = notifications
        self.bridges = bridges
        self.ttl_hours = ttl_hours

    def _serialize(self, row: ApprovalRecord, requester: str | None = None) -> dict:
        return serialize(row, owner_email=self.access.agent_owner(row.workspace_id, row.requested_by),
                         requester_email=requester)

    def read_approval(self, workspace, approval_id, requesting_agent=None):
        approval = self.approvals.get(workspace, approval_id, requesting_agent) if approval_id else None
        if approval is None or approval.workspace_id != workspace or (
                requesting_agent is not None and approval.requested_by != requesting_agent):
            raise ApprovalRefused(404, "Approval not found")
        if requesting_agent is not None:
            return serialize(approval)
        return self._serialize(approval)

    def list_approvals(self, workspace, query):
        rows = self.approvals.page(workspace, query)
        owners = self.access.owners(workspace)
        return {"approvals": [serialize(row, owner_email=owners.get(row.requested_by)) for row in rows],
                "pending_by_agent": self.approvals.pending_by_agent(workspace)}

    def _effective_rules(self, workspace, scope):
        workspace_policy = self.policies.read(workspace, WORKSPACE_SCOPE)
        channel_policy = self.policies.read(workspace, scope) if scope and scope != WORKSPACE_SCOPE else None
        return effective_rules(workspace_policy.rules if workspace_policy else [],
                               channel_policy.rules if channel_policy else [])

    def read_policy(self, workspace, scope):
        workspace_policy = self.policies.read(workspace, WORKSPACE_SCOPE)
        channel_policy = self.policies.read(workspace, scope) if scope != WORKSPACE_SCOPE else None
        return {"scope": scope, "rules": self._effective_rules(workspace, scope),
                "workspace_rules": workspace_policy.rules if workspace_policy else [],
                "channel_rules": channel_policy.rules if channel_policy else [],
                "policies": list(POLICIES), "defaults": []}

    def replace_policy(self, workspace, scope, rules, caller):
        if workspace is None:
            raise ApprovalRefused(404, "Network not found")
        if not self.workspace_access.allowed(workspace, caller, minimum_role="admin"):
            raise ApprovalRefused(403, "Admin role required")
        workspace_id = str(workspace.id)
        self.work.open()
        try:
            clean = validate_rules(rules, lambda email: self.access.reviewer_role(workspace_id, email))
            saved = self.policies.replace(workspace_id, scope, clean, self.access.policy_editor(caller))
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return {"scope": scope, "rules": self._effective_rules(workspace_id, scope), "saved": saved.rules}

    def request_approval(self, workspace, request):
        if request.kind not in KINDS:
            raise ApprovalRefused(400, "Unsupported approval kind")
        self.work.open()
        try:
            if isinstance(workspace, str):
                workspace = self.subjects.workspace(workspace)
            row = self._create_request(workspace, request)
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        if request.include_owner_on_receipt:
            return self._serialize(row, request.requester_email)
        return serialize(row, requester_email=request.requester_email)

    def _create_request(self, workspace, request):
        wid = str(workspace.id)
        owner = self.access.agent_owner(wid, request.agent)
        assignee = normalize_email(request.assignee_email)
        requester = normalize_email(request.requester_email)
        requirements = {}
        rules = self._effective_rules(wid, request.room)
        policy, note = evaluate_policy(rules, request.kind, request.action, request.details,
                                       self.applicability.match, requirements=requirements)
        covered = note is not None or any(
            rule["kind"] in (request.kind, "other") for rule in rules if not rule["kind"].startswith("custom:"))
        if not covered and request.kind in DEFAULT_ASK_KINDS:
            policy = POLICY_ANY if owner else POLICY_ADMIN
        if requirements.get("members"):
            assignee = requirements["members"][0] if len(requirements["members"]) == 1 else None
        elif owner and policy not in (POLICY_ALLOW, POLICY_BLOCK):
            assignee = owner
            requirements["owner_only"] = True
        if (owner and requester and requester != owner and policy != POLICY_BLOCK
                and (covered or requirements.get("members")) and (policy == POLICY_ALLOW or requirements.get("members"))):
            policy, requirements, assignee = POLICY_ANY, {"owner_only": True}, owner
            note = ((note + " ") if note else "") + "Asked for by someone other than the bot's owner, so the owner decides."
        values = {
            "required_role": policy if policy in REQUIRED_MIN_ROLE else POLICY_ANY,
            "assignee_email": assignee, "policy_requirements": requirements or None,
            "status": STATUS_PENDING, "note": note,
        }
        if policy in (POLICY_ALLOW, POLICY_BLOCK):
            values.update(status=STATUS_APPROVED if policy == POLICY_ALLOW else STATUS_REJECTED,
                          resolved_by="policy", resolved_at=_now())
            if policy == POLICY_BLOCK:
                values["note"] = "Blocked by workspace policy." + (" " + note if note else "")
        else:
            values["expires_at"] = _now() + timedelta(hours=self.ttl_hours)
        row = self.staging.create(wid, request, values)
        source = f"openagents:{request.agent}"
        card = self.messages.prepare(workspace, ApprovalMessage(source, request.room, {
            "content": request_text(row, requester), "message_type": "approval",
            "approval": serialize(row, owner_email=owner, requester_email=requester),
            **({"requester_email": requester} if requester else {}),
        }, row.id))
        self.staging.update(row, {"request_event_id": card.id})
        self._post(workspace, card)

        if row.status == STATUS_PENDING:
            task = self.subjects.task(wid, request.room)
            if task is not None and task.status != "need_input":
                self.subjects.park(task)
            title, message = notification_copy(row, requester)
            for recipient in self._recipients(wid, requirements, assignee or owner, row.required_role):
                self.notifications.notify(wid, NotificationDraft(
                    source, title, message, priority="high", channel_name=request.room, reason="approval",
                    recipient_email=recipient, kind=kind_class(request.kind), action_ref=row.id,
                ))
        self.staging.flush()
        return row

    def _recipients(self, workspace, requirements, assignee, role):
        recipients = set(requirements.get("members") or [assignee])
        if recipients == {None} and role in (POLICY_ADMIN, POLICY_OWNER):
            recipients = {email for email, rank in self.access.reviewers(workspace)
                          if email and role_can_resolve(rank, role)} or {None}
        if requirements.get("members") and requirements.get("role_required"):
            recipients.update(email for email, rank in self.access.reviewers(workspace)
                              if role_can_resolve(rank, requirements["role_required"]))
        return recipients

    def decide_approval(self, workspace, approval_id, caller, decision):
        self.work.open()
        try:
            row = self.approvals.lock(str(workspace.id), approval_id)
            if row is None:
                raise ApprovalRefused(404, "Approval not found")
            if row.status != STATUS_PENDING:
                raise ApprovalRefused(400, f"Approval is already {row.status}")
            actor = self.workspace_access.decision_actor(workspace, caller)
            self._check_reviewer(row, actor)
            self._decide(workspace, row, actor, decision)
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        wake = None
        if decision.kind == DecisionKind.APPROVE:
            if row.kind in KINDS and row.status in (STATUS_APPROVED, STATUS_REJECTED):
                wake = self.subjects.decision_delivery(row, hosted_only=True)
            elif row.kind in HELD_WORK and row.status == STATUS_APPROVED:
                wake = self.subjects.decision_delivery(row, hosted_only=False)
        return DecisionReceipt(self._serialize(row), wake)

    def _check_reviewer(self, row, actor):
        if actor is None:
            raise ApprovalRefused(403, "Sign in as a workspace member to resolve approvals")
        if can_resolve(row, actor.id, actor.role):
            return
        if (row.policy_requirements or {}).get("members"):
            raise ApprovalRefused(403, "Only the reviewers required by the policy may resolve this request")
        if row.assignee_email and role_can_resolve(actor.role, row.required_role):
            raise ApprovalRefused(403, f"This request is addressed to {row.assignee_email}; only they or an admin may resolve it")
        raise ApprovalRefused(403, f"This action requires {row.required_role} approval; your role is {actor.role}")

    def _partial_vote(self, row, actor, note):
        requirements = row.policy_requirements or {}
        if not requirements.get("members"):
            return False
        email = normalize_email(actor.id)
        votes = sorted(set(requirements.get("approved_by", [])) | {email})
        updated = {**requirements, "approved_by": votes,
                   "decisions": [*requirements.get("decisions", []),
                                 {"email": email, "role": actor.role, "note": note, "at": _now().isoformat()}]}
        if requirements.get("role_required") and role_can_resolve(actor.role, requirements["role_required"]):
            updated["role_approved"] = True
        self.staging.update(row, {"policy_requirements": updated})
        return not (set(updated["members"]).issubset(votes) and (
            not updated.get("role_required") or updated.get("role_approved")))

    def _decide(self, workspace, row, actor, decision):
        approve = decision.kind == DecisionKind.APPROVE
        note = (decision.note or "").strip() or None
        if approve and self._partial_vote(row, actor, note):
            self.staging.flush()
            card = self.messages.prepare(workspace, ApprovalMessage(f"human:{actor.id}", row.channel_name, {
                "content": f"Approval recorded from {actor.label}; waiting for the remaining reviewers.",
                "message_type": "approval", "approval": self._serialize(row),
            }, row.id))
            self._post(workspace, card)
            return

        self.staging.update(row, {"status": STATUS_APPROVED if approve else STATUS_REJECTED,
                                  "resolved_by": actor.id, "resolved_by_role": actor.role,
                                  "resolved_at": _now(), "note": note})
        if row.kind == SpecialApprovalKind.PUBLIC_SHARE:
            self.bridges.artifact(workspace, row, actor)
            return
        self.staging.flush()
        if row.kind in CONSENT:
            self.bridges.consent(workspace, row, actor)
            return
        if row.kind in HELD_WORK:
            self.bridges.held_work(workspace, row, actor)
            return

        message = self.messages.prepare(workspace, ApprovalMessage(f"human:{actor.id}", row.channel_name, {
            "content": resolution_text(row, actor.label), "message_type": "chat", "sender_type": "human",
            "sender_name": actor.label, "sender_id": actor.id, "mentions": [row.requested_by],
            "approval": self._serialize(row),
        }, row.id, (row.requested_by,)))
        self.staging.update(row, {"resolution_event_id": message.id})
        self._post(workspace, message, pinned=row.requested_by)
        task = self.subjects.task(str(workspace.id), row.channel_name)
        if task is not None and task.status == "need_input":
            self.subjects.unpark(task)
        self.staging.flush()

    def expire_approvals(self, cutoff=None, *, tell_agents=True):
        self.work.open()
        try:
            now = cutoff or _now()
            rows = self.approvals.due(now)
            ids = [row.id for row in rows]
            for row in rows:
                self.staging.update(row, _expiry(now))
            if rows:
                self.staging.flush()
            if tell_agents:
                for row in rows:
                    workspace = self.subjects.workspace(row.workspace_id)
                    if workspace is not None:
                        content = (f"@{row.requested_by} ⌛ Not approved: nobody decided within "
                                   f"{self.ttl_hours} hours, so do not do it: {row.action}")
                        notice = self.messages.prepare(workspace, ApprovalMessage("system:approvals", row.channel_name, {
                            "content": content, "message_type": "chat", "mentions": [row.requested_by],
                            "approval": self._serialize(row),
                        }, row.id, (row.requested_by,)))
                        self._post(workspace, notice)
            self._commit()
            return ids
        except Exception:
            self.work.rollback()
            raise

    def _post(self, workspace, message, *, pinned=None):
        async def stage():
            allowed = authorized_message(message, self.access.message_credential(workspace))
            if allowed is None:
                self.messages.refused(workspace)
                if pinned:
                    raise ApprovalAppendRefused("rejected by guard")
                return False
            return await self.messages.stage(workspace, allowed, pinned=pinned)

        if asyncio.run(stage()) and not pinned:
            self._commit()

    def _commit(self):
        self.work.write()
        self.work.commit()
