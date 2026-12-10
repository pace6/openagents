"""Issue discussion, roster, and linked-work operations."""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, NotRequired, Protocol, Sequence, TypedDict

from app.business.access import Principal
from app.business.approvals import IssueApprovalEntry, IssueApprovalStaging
from app.business.conversations import Message, UnitOfWork
from app.business.issues import (
    IssueAttachments, IssueAuthor, IssueRecord, IssueRejected,
    IssueSignals, Issues, parse_bot_issue_number, select_issue_attachments, set_issue_status,
)
from app.business.room_names import PERSONAL_ONLY, normalize_visibility
from app.business.shared_facts import Access, Agents, Messages, RequestAgent, Rooms

logger = logging.getLogger("app.routers.issues")
WORK_FAILED = "Your comment was saved, but the agent request could not be delivered. Check the linked work before trying again."
RESULT_NOT_FOUND = "Agent reply not found in this issue's linked work"
SharingMode = Literal["yes", "no", "approval"]


class IssueCopyCollision(Exception):
    """The copy transaction hit an integrity error while committing."""


class RosterEntry(TypedDict):
    source: str
    name: str
    removed: NotRequired[bool]


class IssueRoomMember(Protocol):
    agent_name: str


class LinkedIssueRoom(Protocol):
    id: str
    name: str
    status: str
    title: str | None
    visibility: str | None
    service_id: str | None
    last_event_at: int | None
    created_at: datetime
    participants: Sequence[IssueRoomMember]


@dataclass(frozen=True)
class CommentDraft:
    content: str
    file_ids: tuple[str, ...] = ()
    knowledge_ids: tuple[str, ...] = ()
    reply_to_event_id: str | None = None
    source_event_id: Literal[""] | None = None


@dataclass(frozen=True)
class ParticipantEntry:
    kind: Literal["human", "agent"]
    id: str


@dataclass(frozen=True)
class ParticipantFact:
    display_name: str | None
    personal_assistant: bool = False
    agent_status: str | None = None


@dataclass(frozen=True)
class RequestRight:
    personal_assistant: bool
    explicit_grant: bool


@dataclass(frozen=True)
class FileView:
    file_id: str
    filename: str
    content_type: str
    size: int


@dataclass(frozen=True)
class KnowledgeView:
    id: str
    title: str
    slug: str


@dataclass(frozen=True)
class IssueReadback:
    issue: IssueRecord
    participants: list[dict]
    comments: list[dict]
    attachments: list[FileView]
    knowledge: list[KnowledgeView]
    rooms: list[LinkedIssueRoom]
    latest: dict[str, dict]
    approvals: list[IssueApprovalEntry]
    sharing: str


@dataclass(frozen=True)
class CommentReceipt:
    comment: dict
    channel: str | None = None
    dispatch_error: str | None = None
    wake: Message | None = None


@dataclass(frozen=True)
class WorkRequest:
    title: str
    author: IssueAuthor
    agents: tuple[str, ...]
    instruction: str


class IssueDiscussionWork(UnitOfWork, Protocol):
    # [DRIVEN-PORT]: IssueDiscussionWork.commit_copy()
    def commit_copy(self) -> None:
        """Concept: the unit of work of a copied result.
        Contract: commits as `UnitOfWork.commit` does and raises a copy collision when the commit breaks a
        uniqueness rule of the store.
        """


class IssueSharingStore(Protocol):
    # [DRIVEN-PORT]: IssueSharingStore.authors(issue)
    def authors(self, issue: IssueRecord) -> list[IssueAuthor]:
        """Concept: an issue's authors, its sharing preferences and the issue of a work room.
        Contract: loads the authors of the issue's saved comments, one per comment.
        """

    # [DRIVEN-PORT]: IssueSharingStore.sharing(issue, person_email)
    def sharing(self, issue: IssueRecord, person_email: str) -> SharingMode:
        """Concept: an issue's authors, its sharing preferences and the issue of a work room.
        Contract: reads the person's issue-sharing preference; "no" when none is saved.
        """

    # [DRIVEN-PORT]: IssueSharingStore.issued_shares()
    def issued_shares(self) -> list[tuple[str, IssueRecord]]:
        """Concept: an issue's authors, its sharing preferences and the issue of a work room.
        Contract: lists the Workspace's enabled issue-sharing preferences (yes or approval), each as the
        owner's email with its issue.
        """

    # [DRIVEN-PORT]: IssueSharingStore.active_agents()
    def active_agents(self) -> list[RequestAgent]:
        """Concept: an issue's authors, its sharing preferences and the issue of a work room.
        Contract: lists the Workspace's agents that are not removed.
        """

    # [DRIVEN-PORT]: IssueSharingStore.issue_for_room(room, *, task_room)
    def issue_for_room(self, room: LinkedIssueRoom, *, task_room: bool) -> IssueRecord | None:
        """Concept: an issue's authors, its sharing preferences and the issue of a work room.
        Contract: reads the issue linked to the specified work room, or with `task_room` the issue of the
        Task whose room it is; None when there is none.
        """


class IssueDiscussionStore(IssueSharingStore, Protocol):
    # [DRIVEN-PORT]: IssueDiscussionStore.copied(issue_key, event_id)
    def copied(self, issue_key: str, event_id: str) -> dict | None:
        """Concept: stored discussion, roster and linked work.
        Contract: finds a saved copy by issue id and source receipt id and returns its saved fields, or
        None.
        Not guaranteed: an issue number being usable as the stored issue id for a copy-collision lookup.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.append(issue, author, text, file_ids, source_event_id)
    def append(self, issue: IssueRecord, author: IssueAuthor, text: str, file_ids: list[str],
               source_event_id: str | None) -> object:
        """Concept: stored discussion, roster and linked work.
        Contract: stages a comment, or a result when it has a source event id, with its files and its issue
        activity, in the unit of work; returns the staged comment.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.comment_receipt(comment)
    def comment_receipt(self, comment: object) -> dict:
        """Concept: stored discussion, roster and linked work.
        Contract: returns the saved fields of a comment.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.discussion(issue, rooms, limit)
    def discussion(self, issue: IssueRecord, rooms: list[LinkedIssueRoom], limit: int | None = None) -> list[dict]:
        """Concept: stored discussion, roster and linked work.
        Contract: loads the issue's comments and the eligible work replies in the supplied rooms, up to the
        limit when given.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.latest(rooms)
    def latest(self, rooms: list[LinkedIssueRoom]) -> dict[str, dict]:
        """Concept: stored discussion, roster and linked work.
        Contract: returns the latest agent reply per requested room, by room name, with its id, author and
        content.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.save_sharing(issue, person_email, mode)
    def save_sharing(self, issue: IssueRecord, person_email: str, mode: SharingMode) -> None:
        """Concept: stored discussion, roster and linked work.
        Contract: stages the person's issue-sharing preference, in the unit of work.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.stage_task_work_link(issue_id, room_name)
    def stage_task_work_link(self, issue_id: str, room_name: str) -> None:
        """Concept: stored discussion, roster and linked work.
        Contract: stages an absent link between the issue and the named room, without a commit or an
        activity change. It stages nothing when the issue or the room is not found in the Workspace.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.issue_by_id(issue_id)
    def issue_by_id(self, issue_id: str) -> IssueRecord | None:
        """Concept: stored discussion, roster and linked work.
        Contract: finds the issue of the Workspace by its stored id, or None.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.task_context(issue_id)
    def task_context(self, issue_id: str) -> tuple[IssueRecord | None, list[tuple[str, str]]]:
        """Concept: stored discussion, roster and linked work.
        Contract: reads the issue and its ten most recent non-status comments, newest first, for the Task;
        no issue and no comments when the issue is not found.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.knowledge_references(ids)
    def knowledge_references(self, ids: Sequence[str]) -> list[KnowledgeView]:
        """Concept: stored discussion, roster and linked work.
        Contract: returns the active Knowledge entries among the ids, through Knowledge's
        `active_references`.
        """

    # [DRIVEN-PORT]: IssueDiscussionStore.ordered_files(ids)
    def ordered_files(self, ids: Sequence[str]) -> list[FileView]:
        """Concept: stored discussion, roster and linked work.
        Contract: returns the active files among the ids, in the requested order.
        """


class IssueRequestRight(Protocol):
    # [DRIVEN-PORT]: IssueRequestRight.can_request(agent, email)
    def can_request(self, agent: RequestAgent, email: str | None) -> RequestRight:
        """Concept: the right to ask an agent on an issue.
        Contract: returns whether the agent is the personal assistant and whether the person holds an
        explicit act right on the agent, read through `access_model.explain` and `personal_assistant.is_yumi`
        without room sharing. A removed agent, the personal assistant and a caller with no email have no
        grant. Sharing/Workspace push 2 moves the `explain` read.
        Not guaranteed: that the right stays true after the request's transaction.
        """


class IssueDiscussionAccess(IssueRequestRight, Protocol):
    # [DRIVEN-PORT]: IssueDiscussionAccess.participant(kind, key)
    def participant(self, kind: str, key: str) -> ParticipantFact | None:
        """Concept: visibility, membership and request-right facts.
        Contract: returns the person's Workspace membership, or the agent's status and personal-assistant
        identity; None for a person who is not a member or an agent that is not one. It checks the agent's
        identity through `personal_assistant.is_yumi` until the personal assistant's rules move.
        Not guaranteed: that an eligible agent is online.
        """

    # [DRIVEN-PORT]: IssueDiscussionAccess.owner_name(email)
    def owner_name(self, email: str | None) -> str | None:
        """Concept: visibility, membership and request-right facts.
        Contract: reads the agent owner's display name from the user record when present.
        """

    # [DRIVEN-PORT]: IssueDiscussionAccess.file_facts(ids, reader)
    def file_facts(self, ids: Sequence[str], reader: Principal) -> list[tuple[FileView, bool]]:
        """Concept: visibility, membership and request-right facts.
        Contract: returns the active files among the ids with the caller's read access, through Files'
        FileAccess with one held reader for the selection.
        Not guaranteed: that a fact stays true after the request's transaction.
        """

    # [DRIVEN-PORT]: IssueDiscussionAccess.knowledge_facts(ids, reader)
    def knowledge_facts(self, ids: Sequence[str], reader: Principal) -> list[tuple[KnowledgeView, bool]]:
        """Concept: visibility, membership and request-right facts.
        Contract: returns the active Knowledge entries among the ids with the caller's read access, through
        Knowledge's `active_facts`.
        Not guaranteed: that a fact stays true after the request's transaction.
        """


class IssueWorkRooms(Protocol):
    # [DRIVEN-PORT]: IssueWorkRooms.workspace_id()
    def workspace_id(self) -> str:
        """Concept: the work room of an issue request and its post.
        Contract: names the Workspace of the operation's scope.
        """

    # [DRIVEN-PORT]: IssueWorkRooms.event_write_allowed()
    def event_write_allowed(self) -> bool:
        """Concept: the work room of an issue request and its post.
        Contract: asks SharedEventAccess whether the Workspace's current shared credential may write an
        event.
        """

    # [DRIVEN-PORT]: IssueWorkRooms.stage_room(request)
    def stage_room(self, request: WorkRequest) -> str:
        """Concept: the work room of an issue request and its post.
        Contract: stages a public work room with the request's title and agents through Room's
        `stage_create_room`, in the caller's unit of work, and returns its new name. A person named by
        email owns the room.
        Not guaranteed: a commit; that Room accepts the room.
        """

    # [DRIVEN-PORT]: IssueWorkRooms.stage_post(room, request, content, files)
    def stage_post(self, room: str, request: WorkRequest, content: str, files: list[FileView]) -> Message:
        """Concept: the work room of an issue request and its post.
        Contract: stages the kickoff or continuation in the room through Room's `stage_message`, with the
        shared Workspace credential and the leading-mention rule, addressed to the request's agents, in the
        caller's transaction. It returns the staged message. Room can hold the request for approval.
        Not guaranteed: a commit; that Room accepts the post.
        """


class IssueDiscussionSignals(IssueSignals, Protocol):
    # [DRIVEN-PORT]: IssueDiscussionSignals.result_shared(issue, sharer, result_author, content)
    def result_shared(self, issue: IssueRecord, sharer: IssueAuthor, result_author: IssueAuthor, content: str) -> None:
        """Concept: an issue discussion's in-app notifications.
        Contract: stages a notification for followers when an agent result is copied, in the issue's unit
        of work. The actor and people without Workspace membership are excluded.
        Not guaranteed: device push for an issue notification.
        """

    # [DRIVEN-PORT]: IssueDiscussionSignals.participants_added(issue, author, recipients)
    def participants_added(self, issue: IssueRecord, author: IssueAuthor, recipients: set[str]) -> None:
        """Concept: an issue discussion's in-app notifications.
        Contract: stages a notification for newly added followers, in the issue's unit of work. The actor
        and people without Workspace membership are excluded.
        Not guaranteed: device push for an issue notification.
        """


class IssueDiscussionPort(Protocol):
    # [DRIVING-PORT]: IssueDiscussionPort.comment(key, author, reader, draft)
    def comment(self, key: str, author: IssueAuthor | None, reader: Principal, draft: CommentDraft) -> CommentReceipt:
        """Use case: I2.1.
        Concept: a comment on an issue, optionally asking agents to work in a linked room.
        Contract: in one unit of work, locks the issue and commits the comment, the issue activity, the
        attachment visibility changes and its signals together; attachments are checked as open_issue
        checks them. Only a human comment takes files, Knowledge references or a reply to linked work; a
        reply must name a qualifying agent chat in a visible linked room, and every tagged agent must be in
        that room. An agent's comment starts no work and sends no signal.
        Agents tagged in a human comment are then asked to work. The candidates are the exact handles in
        ordinary text (not in code, quoted lines, email addresses or longer handles), less members marked
        removed. An explicit reply uses its room; otherwise the room is the latest, by activity time,
        creation time and name, of the active, visible rooms that do not provide a service and include
        every candidate. After the commit the request right is checked on current facts, except for the
        machine caller; a refusal keeps the comment and reports the last refusal and its owner. Then, each
        in its own unit of work: a public work room with the issue's title and the chosen agents, owned by
        the person a source email names, is created and linked when none is linked yet; the kickoff (the
        instruction, the issue's title and description, the latest twenty eligible discussion entries from
        public linked rooms that do not provide a service, active Knowledge references and attachments) or
        the continuation (the comment and its attachments) is posted, and Room may hold it for approval;
        the issue moves from open to in progress, with no activity comment, even when approval is pending,
        and the hosted wake follows that commit. Just before the room creation and the post, it asks
        whether the Workspace's current shared credential is accepted for an event write. Issues does not
        publish the post to the feed; the connector sees it through its stream and poll. A failure of one
        of these effects, or of preparing the room draft or the kickoff, keeps what earlier steps saved and
        is reported in the receipt's dispatch error; a failed progress write schedules no wake. It refuses a missing issue, a missing, hidden or wrong reply reference
        and an unavailable attachment ("missing"); an empty comment, a source that may not comment and tags
        that do not fit the reply's room ("invalid"); an inactive or service room and a tag in a closed
        issue ("conflict"); and a private attachment the caller may not share ("forbidden").
        Not guaranteed: that the tagged work starts.
        """

    # [DRIVING-PORT]: IssueDiscussionPort.copy_linked_result(key, author, reader, event_id, draft)
    def copy_linked_result(self, key: str, author: IssueAuthor | None, reader: Principal,
                           event_id: str, draft: CommentDraft) -> CommentReceipt:
        """Use case: I2.3.
        Concept: a linked agent result copied into the issue by its source event id.
        Contract: in one unit of work, locks the issue and commits a copy of a qualifying agent chat of a
        visible linked room, under the event's author, with its source id and the follower signals. A
        result already copied returns the stored receipt, before the remaining fields are checked, and
        rolls back to release the lock. When the commit collides with another copy of the same result, it
        rolls back and returns the winner's receipt, looked up by the submitted issue key and source; that
        lookup can fail for a numeric key, which leaves the write failure as the error. An explicitly empty
        source id fails the database reference check and saves nothing. It refuses a missing issue and a refused source ("missing"), and attachments, a reply
        reference, Knowledge references or an empty result ("invalid").
        """

    # [DRIVING-PORT]: IssueDiscussionPort.bot_comment(number, agent, text)
    def bot_comment(self, number: int | str | None, agent: str, text: str) -> IssueRecord:
        """Use case: I2.2.
        Concept: a comment an agent leaves on an issue with its tool.
        Contract: in one unit of work, saves the text as the agent's comment with the issue signals and
        commits; returns the issue. It starts no work. It refuses an empty text and a missing or invalid
        number ("invalid"), and a number no issue uses ("missing").
        """

    # [DRIVING-PORT]: IssueDiscussionPort.link_room(key, reader, room)
    def link_room(self, key: str, reader: Principal, room: str) -> None:
        """Use case: I2.4.
        Concept: a room linked to an issue.
        Contract: in one unit of work, looks up and locks the issue, then checks the room, links it and
        commits. Linking is
        idempotent for the link and updates the issue's activity time on every successful request. It
        refuses a missing issue, then a room that is missing, deleted or hidden from the reader
        ("missing").
        """

    # [DRIVING-PORT]: IssueDiscussionPort.add_participants(key, author, entries)
    def add_participants(self, key: str, author: IssueAuthor, entries: list[ParticipantEntry]) -> list[RosterEntry]:
        """Use case: I2.5.
        Concept: people or agents added to an issue's roster.
        Contract: in one unit of work, locks the issue, adds the entries to its roster, notifies the newly
        added followers and commits; returns the roster. It accepts an existing Workspace member or an
        agent that is not removed; adding an agent again replaces its removal entry. No participant is
        added when any proposed addition is refused. It refuses a missing issue ("missing"), the personal assistant ("forbidden"), and a
        person who is not a Workspace member or an agent that is missing or removed ("invalid").
        """

    # [DRIVING-PORT]: IssueDiscussionPort.remove_agent(key, entry)
    def remove_agent(self, key: str, entry: ParticipantEntry) -> None:
        """Use case: I2.6.
        Concept: an agent removed from an issue's roster.
        Contract: in one unit of work, locks the issue, adds a removal entry for the agent, even for a name
        absent from the roster, and commits. It refuses a missing issue ("missing") and the removal of a
        person ("invalid").
        """

    # [DRIVING-PORT]: IssueDiscussionPort.set_agent_sharing(key, person, mode)
    def set_agent_sharing(self, key: str, person: IssueAuthor | None, mode: SharingMode) -> None:
        """Use case: I2.7.
        Concept: a person's request rule for their own agents on an issue.
        Contract: in one unit of work, locks the issue, saves the person's preference, adds the person to
        the roster, keeps the issue's activity time and commits. It refuses a missing issue ("missing") and
        an unsigned caller ("forbidden").
        """

    # [DRIVING-PORT]: IssueDiscussionPort.read_discussion(key, reader)
    def read_discussion(self, key: str, reader: Principal) -> IssueReadback:
        """Use case: I2.8.
        Concept: an issue with its discussion.
        Contract: returns the issue, its effective roster, its attached Files and Knowledge that the reader
        may read, and its discussion: the stored comments, the issue-request approvals in the linked rooms
        the reader can read and the nonblank agent chat of those work rooms (not ordinary team-channel
        messages), ordered by creation time then id. A stored copy suppresses the projection of the same
        result. An entry from an active room that provides no service carries its room's name for a reply. It commits nothing. It refuses a missing
        issue ("missing").
        """

    # [DRIVING-PORT]: IssueDiscussionPort.stage_task_work_link(issue_id, room_name)
    def stage_task_work_link(self, issue_id: str, room_name: str) -> None:
        """Use case: I3.3.
        Concept: a Task's work room linked to its issue.
        Contract: stages the link between the issue and the named room in the caller's transaction, without
        opening or committing a unit of work and without updating issue activity. Task assignment's adapter
        (app/infrastructure/postgres/task_assignment.py) calls it.
        Not guaranteed: a commit.
        """

    # [DRIVING-PORT]: IssueDiscussionPort.task_context(issue_id, knowledge_ids)
    def task_context(self, issue_id: str | None, knowledge_ids: Sequence[str]) -> str:
        """Use case: I3.3.
        Concept: the issue and Knowledge context of a Task's kickoff.
        Contract: returns the text of the issue with its latest comments and the named active Knowledge
        entries, read on the caller's session. Task assignment's adapter
        (app/infrastructure/postgres/task_assignment.py) calls it.
        """

    # [DRIVING-PORT]: IssueDiscussionPort.task_attachments(issue_id, file_ids)
    def task_attachments(self, issue_id: str | None, file_ids: Sequence[str]) -> list[FileView]:
        """Use case: I3.3.
        Concept: the files a Task's kickoff carries.
        Contract: returns the active files among the Task's own and its issue's, read on the caller's
        session. Task assignment's adapter (app/infrastructure/postgres/task_assignment.py) calls it.
        """

    # [DRIVING-PORT]: IssueDiscussionPort.issue_for_room(room)
    def issue_for_room(self, room: LinkedIssueRoom | None) -> IssueRecord | None:
        """Use case: R5.1, E2.6.
        Concept: the issue attached to a work room.
        Contract: returns the issue linked to the work room or to its Task, or None, read on the caller's
        session with no commit or rollback. It answers None, reading nothing, for a room whose name is not
        a task room's or an issue work room's. Room routing and approval also call it.
        """

    # [DRIVING-PORT]: IssueDiscussionPort.request_access(issue, agent, email)
    def request_access(self, issue: IssueRecord, agent: RequestAgent | None, email: str | None) -> SharingMode:
        """Use case: R5.1.
        Concept: whether an agent can be asked to work on an issue.
        Contract: returns yes, approval or no. An explicit agent work right is enough; otherwise the
        requester, the owner and the agent must belong to the effective roster, taken from all linked rooms
        that are not deleted, and the owner's issue preference decides. The personal assistant cannot be
        requested. It reads on the caller's session with no commit or rollback. Room routing and approval,
        Tasks and Sharing also call it.
        Not guaranteed: that the right stays true after the read.
        """

    # [DRIVING-PORT]: IssueDiscussionPort.shared_agents()
    def shared_agents(self) -> set[str]:
        """Use case: S1.5.
        Concept: the agents shared through issues.
        Contract: returns the names of the agents that are not removed whose owner enabled issue sharing on
        an issue where both the owner and the agent are in the effective roster. It reads on the caller's
        session with no commit or rollback.
        """

    # [DRIVING-PORT]: IssueDiscussionPort.people(issue)
    def people(self, issue: IssueRecord) -> set[str]:
        """Use case: E2.6.
        Concept: the people in an issue's effective roster.
        Contract: returns the people in the issue's effective roster, taken from its linked rooms and its
        comment authors, read on the caller's session. Approval also calls it.
        """


def effective_roster(creator: IssueAuthor, authors: Sequence[IssueAuthor], rooms: Sequence[LinkedIssueRoom],
                     overrides: Sequence[RosterEntry]) -> list[RosterEntry]:
    people: dict[str, RosterEntry] = {}
    for author in (creator, *authors):
        people[author.source] = {"source": author.source, "name": author.name or author.source.split(":", 1)[-1]}
    for room in rooms:
        for agent in room.participants:
            source = f"openagents:{agent.agent_name}"
            people[source] = {"source": source, "name": agent.agent_name}
    for entry in overrides:
        if entry.get("removed"):
            people.pop(entry["source"], None)
        else:
            people[entry["source"]] = entry
    return list(people.values())


def public_room(room: LinkedIssueRoom) -> bool:
    """A room with no visibility, or one not recognised, counts as public."""
    return (normalize_visibility(room.visibility, "public") or "public") == "public"


def mentioned_issue_agents(text: str, candidates: Sequence[str]) -> list[str]:
    prose = re.sub(r"```[\s\S]*?```|`[^`\n]*`|(?m:^>.*$)", "", text)
    return [name for name in candidates if re.search(r"(?<![\w@])@" + re.escape(name) + r"(?![\w@-]|\.[\w-])", prose)]


def issue_followers(issue: IssueRecord) -> set[str]:
    sources = [issue.created_by, issue.assignee] + [
        entry["source"] for entry in issue.participants or [] if not entry.get("removed")
    ]
    return {source.removeprefix("human:").lower() for source in sources
            if source and source.startswith("human:") and "@" in source}


def request_access_from_facts(agent: RequestAgent | None, email: str | None, right: RequestRight,
                              sources: set[str], sharing: SharingMode) -> SharingMode:
    if right.personal_assistant or not agent or agent.status == "removed" or not email:
        return "no"
    if right.explicit_grant:
        return "yes"
    owner = (agent.owner_email or "").strip().lower()
    if sharing in ("yes", "approval") and {f"human:{owner}", f"human:{email}", f"openagents:{agent.agent_name}"}.issubset(sources):
        return sharing
    return "no"


class IssueSharingReads:
    def __init__(self, issues: Issues, discussion: IssueSharingStore, access: IssueRequestRight):
        self.issues = issues
        self.discussion = discussion
        self.access = access

    def _roster(self, issue, rooms):
        return effective_roster(IssueAuthor(issue.created_by, issue.created_by_name or ""),
                                self.discussion.authors(issue), rooms, issue.participants or [])

    def _sources(self, issue):
        return {entry["source"] for entry in self._roster(issue, self.issues.linked_rooms(issue))}

    def people(self, issue: IssueRecord) -> set[str]:
        return {source.removeprefix("human:") for source in self._sources(issue) if source.startswith("human:")}

    def request_access(self, issue: IssueRecord, agent: RequestAgent | None, email: str | None) -> SharingMode:
        if agent is None:
            return "no"
        right = self.access.can_request(agent, email)
        if right.personal_assistant or agent.status == "removed" or not email or right.explicit_grant:
            return request_access_from_facts(agent, email, right, set(), "no")
        sources = self._sources(issue)
        owner = (agent.owner_email or "").strip().lower()
        required = {f"human:{owner}", f"human:{email}", f"openagents:{agent.agent_name}"}
        mode = self.discussion.sharing(issue, owner) if required.issubset(sources) else "no"
        return request_access_from_facts(agent, email, right, sources, mode)

    def issue_for_room(self, room: LinkedIssueRoom | None) -> IssueRecord | None:
        if room is None or not room.name.startswith(("task:", "issue-work-")):
            return None
        return self.discussion.issue_for_room(room, task_room=room.name.startswith("task:"))

    def shared_agents(self) -> set[str]:
        settings = self.discussion.issued_shares()
        members = self.discussion.active_agents()
        names = set()
        for email, issue in settings:
            sources = self._sources(issue)
            if f"human:{email}" in sources:
                names.update(member.agent_name for member in members if (member.owner_email or "").lower() == email
                             and f"openagents:{member.agent_name}" in sources)
        return names

class IssueDiscussions(IssueSharingReads):
    def __init__(self, work: IssueDiscussionWork, issues: Issues, discussion: IssueDiscussionStore,
                 access: IssueDiscussionAccess, attachments: IssueAttachments, signals: IssueDiscussionSignals,
                 approvals: IssueApprovalStaging, rooms: IssueWorkRooms, shared_rooms: Rooms, agents: Agents,
                 messages: Messages, room_access: Access):
        super().__init__(issues, discussion, access)
        self.work = work
        self.attachments = attachments
        self.signals = signals
        self.approvals = approvals
        self.rooms = rooms
        self.shared_rooms = shared_rooms
        self.agents = agents
        self.messages = messages
        self.room_access = room_access

    @contextmanager
    def _transaction(self):
        self.work.open()
        try:
            yield
        except Exception:
            self.work.rollback()
            raise

    def _commit(self):
        self.work.write()
        self.work.commit()

    def _issue(self, key, *, lock=False):
        issue = self.issues.get(key, lock=lock)
        if issue is None:
            raise IssueRejected("missing", "Issue not found")
        return issue

    def _can_view_room(self, reader, name):
        # A room name that names no room counts as readable: there is nothing to protect.
        if not name:
            return True
        room = self.shared_rooms.room(name)
        return room is None or self.room_access.can_view_room(reader, room)

    def _room(self, name):
        room = self.shared_rooms.room(name)
        return None if room is None or room.status == "deleted" else room

    def _visible_rooms(self, issue, reader):
        return [room for room in self.issues.linked_rooms(issue) if self._can_view_room(reader, room.name)]

    def _require_visible_room(self, reader, name):
        room = self._room(name)
        if room is None or not self.room_access.can_view_room(reader, room):
            raise IssueRejected("missing", "Thread not found")
        return room

    def link_room(self, key, reader, room):
        with self._transaction():
            issue = self._issue(key, lock=True)
            channel = self._require_visible_room(reader, room)
            self.issues.link_room(issue, str(channel.id))
            self._commit()

    def stage_task_work_link(self, issue_id, room_name):
        self.discussion.stage_task_work_link(issue_id, room_name)

    def add_participants(self, key, author, entries):
        with self._transaction():
            issue = self._issue(key, lock=True)
            roster = {entry["source"]: entry for entry in issue.participants or []}
            followers = issue_followers(issue)
            for entry in entries:
                identity = entry.id.strip()
                if entry.kind == "human":
                    identity = identity.lower()
                fact = self.access.participant(entry.kind, identity)
                if fact and fact.personal_assistant:
                    raise IssueRejected("forbidden", PERSONAL_ONLY)
                if not fact or fact.agent_status == "removed":
                    raise IssueRejected("invalid", "Choose an existing workspace member or agent")
                source = f"{'human' if entry.kind == 'human' else 'openagents'}:{identity}"
                roster[source] = {"source": source, "name": fact.display_name or identity}
            issue.participants = list(roster.values())
            self.issues.touch(issue)
            self.issues.save(issue)
            self.signals.participants_added(issue, author, issue_followers(issue) - followers)
            self._commit()
            return issue.participants

    def remove_agent(self, key, entry):
        with self._transaction():
            issue = self._issue(key, lock=True)
            if entry.kind != "agent":
                raise IssueRejected("invalid", "Only agents can be removed from an issue")
            name = entry.id.strip()
            source = f"openagents:{name}"
            roster = {row["source"]: row for row in issue.participants or []}
            roster[source] = {"source": source, "name": name, "removed": True}
            issue.participants = list(roster.values())
            self.issues.touch(issue)
            self.issues.save(issue)
            self._commit()

    def set_agent_sharing(self, key, person, mode):
        with self._transaction():
            issue = self._issue(key, lock=True)
            if person is None:
                raise IssueRejected("forbidden", "Sign in to manage sharing of your agents")
            self.discussion.save_sharing(issue, person.source.removeprefix("human:"), mode)
            roster = {row["source"]: row for row in issue.participants or []}
            roster[person.source] = {"source": person.source, "name": person.name}
            issue.participants = list(roster.values())
            self.issues.save(issue)
            self._commit()

    def _read_attachments(self, ids, reader):
        return [file for file, allowed in self.access.file_facts(ids, reader) if allowed]

    def _add_agent_details(self, issue, people, email):
        for person in people:
            source = person["source"]
            if source.startswith("openagents:"):
                member = self.agents.agent(source.removeprefix("openagents:"))
                owner = member.owner_email if member else None
                person.update(owner_email=owner, owner_name=self.access.owner_name(owner),
                              request_access=self.request_access(issue, member, email))

    def read_discussion(self, key, reader):
        issue = self._issue(key)
        rooms = self._visible_rooms(issue, reader)
        latest = self.discussion.latest(rooms)
        comments = self.discussion.discussion(issue, rooms)
        approvals = self.approvals.discussion_approvals(issue.workspace_id, [room.name for room in rooms])
        people = [dict(entry) for entry in self._roster(issue, rooms)]
        ids = {id_ for comment in comments for id_ in comment.get("file_ids") or []}
        if ids:
            files = {file.file_id: file for file in self._read_attachments(list(ids), reader)}
            for comment in comments:
                comment["attachments"] = [files[id_] for id_ in comment.get("file_ids") or [] if id_ in files]
        self._add_agent_details(issue, people, reader.email)
        mode = self.discussion.sharing(issue, reader.email) if reader.email else "no"
        attachments = self._read_attachments(issue.file_ids or [], reader)
        knowledge = [entry for entry, allowed in self.access.knowledge_facts(issue.knowledge_ids or [], reader) if allowed]
        # Roster members are no longer held here. Approval reads each owner at this later point.
        receipts = [self.approvals.discussion_receipt(approval) for approval in approvals]
        return IssueReadback(issue, people, comments, attachments, knowledge, rooms, latest, receipts, mode)

    def _is_agent_result(self, event, rooms):
        return bool(event and event.network_id == self.rooms.workspace_id()
                    and event.target in {f"channel/{room.name}" for room in rooms}
                    and event.type == "workspace.message.posted" and event.source.startswith("openagents:")
                    and (event.payload or {}).get("message_type", "chat") == "chat")

    def _comment_targets(self, issue, reader, draft, *, human):
        visible, targets = [], []
        if human:
            visible = self._visible_rooms(issue, reader)
            roster = {person["source"] for person in self._roster(issue, visible)}
            active = sorted(member.agent_name for member in self.discussion.active_agents()
                            if f"openagents:{member.agent_name}" in roster)
            targets = mentioned_issue_agents(draft.content.strip(), active)
            if targets and issue.status == "closed":
                raise IssueRejected("conflict", "Reopen the issue before asking an agent to work")

        if draft.reply_to_event_id:
            # A result in a room the reader cannot see is not in `visible`, so it is not found.
            event = self.messages.get(draft.reply_to_event_id)
            if not human:
                raise IssueRejected("invalid", "Only human comments can reply to agent work")
            if not self._is_agent_result(event, visible):
                raise IssueRejected("missing", RESULT_NOT_FOUND)
            room = next(room for room in visible if event.target == f"channel/{room.name}")
            if room.status != "active" or room.service_id:
                raise IssueRejected("conflict", "This thread cannot receive replies")
            if not targets or not set(targets).issubset({member.agent_name for member in room.participants}):
                raise IssueRejected("invalid", "Mention an agent in the thread you are replying to")
            return targets, room

        candidates = [room for room in visible if targets and room.status == "active" and not room.service_id
                      and set(targets).issubset({member.agent_name for member in room.participants})]
        return targets, max(candidates, key=lambda room: (room.last_event_at or 0, room.created_at, room.name), default=None)

    def comment(self, key, author, reader, draft):
        with self._transaction():
            issue = self._issue(key, lock=True)
            if author is None:
                raise IssueRejected("invalid", "Source must identify a human or agent")
            human = author.source.startswith("human:")
            files = self._comment_files(draft, reader, human)
            content = draft.content.strip()
            if not content and not files:
                raise IssueRejected("invalid", "Comment cannot be empty")
            targets, reply_room = self._comment_targets(issue, reader, draft, human=human)
            content += self._comment_context(draft, reader, human)
            written = self.discussion.append(issue, author, content, files, draft.source_event_id)
            if human:
                self.signals.activity(issue, author, draft.content, "commented on")
            self._commit()
            receipt = self.discussion.comment_receipt(written)
        return self._dispatch_after_comment(issue, author, reader, content, files, targets, reply_room, receipt)

    def _comment_files(self, draft, reader, human):
        if not draft.file_ids:
            return []
        if not human:
            raise IssueRejected("invalid", "Only human comments can attach files")
        _, files = select_issue_attachments(self.attachments, [], draft.file_ids, reader)
        return files

    def _comment_context(self, draft, reader, human):
        if not draft.knowledge_ids:
            return ""
        if not human:
            raise IssueRejected("invalid", "Only human requests can attach knowledge context")
        ids, _ = select_issue_attachments(self.attachments, draft.knowledge_ids, [], reader)
        return self._knowledge_block(ids)

    def copy_linked_result(self, key, author, reader, event_id, draft):
        with self._transaction():
            issue = self._issue(key, lock=True)
            if author is None:
                raise IssueRejected("invalid", "Source must identify a human or agent")
            event = self.messages.get(event_id)
            if event and (event.target or "").startswith("channel/") and not self._can_view_room(reader, event.target[8:]):
                event = None
            if not self._is_agent_result(event, self.issues.linked_rooms(issue)):
                raise IssueRejected("missing", RESULT_NOT_FOUND)
            existing = self.discussion.copied(issue.id, event.id)
            if existing:
                self.work.rollback()
                return CommentReceipt(existing)
            result_author = IssueAuthor(event.source, event.source.removeprefix("openagents:"))
            content = (event.payload or {}).get("content", "").strip()
            self._comment_files(draft, reader, False)
            if not content:
                raise IssueRejected("invalid", "Comment cannot be empty")
            self._comment_targets(issue, reader, draft, human=False)
            self._comment_context(draft, reader, False)
            written = self.discussion.append(issue, result_author, content, [], event_id)
            self.signals.result_shared(issue, author, result_author, content)
            self.work.write()
            try:
                self.work.commit_copy()
            except IssueCopyCollision:
                self.work.rollback()
                # The historical fallback uses the route key, including when it is a number.
                winner = self.discussion.copied(key, event_id)
                if winner is None:
                    raise
                return CommentReceipt(winner)
            return CommentReceipt(self.discussion.comment_receipt(written))

    def bot_comment(self, number, agent, text):
        if not text:
            raise IssueRejected("invalid", "A comment needs text.")
        number = parse_bot_issue_number(number)
        if number is None:
            raise IssueRejected("invalid", "Name the issue by its number (12 for #12).")
        with self._transaction():
            issue = self.issues.get(number, lock=True)
            if issue is None:
                raise IssueRejected("missing", f"There is no issue #{number}. List the issues to find its number.")
            author = self.issues.agent_author(agent)
            self.discussion.append(issue, author, text[:50000], [], None)
            self.signals.activity(issue, author, text, "commented on")
            self._commit()
            return issue

    def _dispatch_after_comment(self, issue, author, reader, content, files, targets, reply_room, receipt):
        permitted, warning = [], None
        for name in targets:
            member = self.agents.agent(name)
            if reader.kind != "machine" and self.request_access(issue, member, author.source.removeprefix("human:")) == "no":
                owner = member.owner_email if member else None
                label = self.access.owner_name(owner) or owner or "the owner"
                warning = (f"Your comment was posted, but {name} wasn’t asked to work. Ask {label} to enable "
                           "sharing or require approval in this issue’s Details.")
            else:
                permitted.append(name)
        if not permitted:
            return CommentReceipt(receipt, dispatch_error=warning)

        try:
            request = WorkRequest("" if reply_room else issue.title, author, tuple(permitted), content)
            if reply_room:
                channel = reply_room.name
                wake = self._post_work(channel, request, content, self.discussion.ordered_files(files))
            else:
                discussion = self._public_kickoff_discussion(issue)
                channel = self._create_work_room(request)
                self._link_work_room(issue, channel)
                attachments = self.task_attachments(issue.id, files)
                wake = self._post_work(channel, request, self._kickoff_text(issue, request, discussion), attachments)
            self._record_work_progress(issue.id)
        except Exception:
            logger.exception("Issue comment saved but agent dispatch failed")
            return CommentReceipt(receipt, dispatch_error=WORK_FAILED)
        return CommentReceipt(receipt, channel, warning, wake)

    def _create_work_room(self, request):
        with self._transaction():
            if not self.rooms.event_write_allowed():
                raise IssueRejected("forbidden", "rejected by guard")
            room = self.rooms.stage_room(request)
            self._commit()
            return room

    def _link_work_room(self, issue, room):
        with self._transaction():
            channel = self._room(room)
            if channel is None:
                raise IssueRejected("missing", "Thread not found")
            self.issues.link_room(issue, str(channel.id))
            self._commit()

    def _post_work(self, room, request, text, files):
        with self._transaction():
            if not self.rooms.event_write_allowed():
                raise IssueRejected("forbidden", "rejected by guard")
            posted = self.rooms.stage_post(room, request, text, files)
            self._commit()
            return posted

    def _record_work_progress(self, issue_id):
        with self._transaction():
            issue = self._issue(issue_id, lock=True)
            if issue.status == "open":
                set_issue_status(issue, "in_progress")
                self.issues.save(issue)
            # End the locked transaction even when the issue is already in progress.
            self._commit()

    def _public_kickoff_discussion(self, issue):
        public = [room for room in self.issues.linked_rooms(issue)
                  if not room.service_id and public_room(room)]
        comments = self.discussion.discussion(issue, public, limit=20)
        return "\n\n".join(f"{comment['author_name'] or comment['author']} ({comment['author']}): "
                           f"{comment['content'][:4000]}{' [truncated]' if len(comment['content']) > 4000 else ''}"
                           for comment in comments)

    def _kickoff_text(self, issue, request, discussion):
        return (
            f"{' '.join('@' + agent for agent in request.agents)}\n\nRequested work: {request.instruction.strip()}\n\n"
            f"Issue: {issue.title}\n{issue.description[:20000]}\n\nRecent discussion:\n{discussion}\n\n"
            f"{self._knowledge_block(issue.knowledge_ids or [])}\n\n"
            "Post your findings or deliverable here for the team to review. "
            "The issue stays open until the team decides it is resolved."
        )

    def task_attachments(self, issue_id, file_ids):
        issue = self.discussion.issue_by_id(issue_id) if issue_id else None
        ids = list(dict.fromkeys([*((issue.file_ids or []) if issue else []), *file_ids]))
        return self.discussion.ordered_files(ids)

    def task_context(self, issue_id, knowledge_ids):
        context, ids = "", list(knowledge_ids)
        if issue_id:
            issue, comments = self.discussion.task_context(issue_id)
            if issue:
                ids = list(dict.fromkeys([*(issue.knowledge_ids or []), *ids]))
                discussion = "\n\n".join(f"{author}: {content[:2000]}" for author, content in reversed(comments))
                context = f"\n\nRelated issue: {issue.title}\n{issue.description[:10000]}\n\nRecent discussion:\n{discussion}"
        return context + self._knowledge_block(ids)

    def _knowledge_block(self, ids):
        entries = self.discussion.knowledge_references(ids)
        if not entries:
            return ""
        lines = "\n".join(f"- “{entry.title}” → @knowledge:{entry.slug}" for entry in entries)
        return "\n\nContext documents — read each with your knowledge tool before starting:\n" + lines
