"""Issue discussion, roster, and linked-work operations."""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, NotRequired, Protocol, Sequence, TypedDict

from app.business.approvals import IssueApprovalEntry, IssueApprovalStaging
from app.business.conversations import Message, UnitOfWork
from app.business.issues import (
    IssueAttachmentReader, IssueAttachments, IssueAuthor, IssueRecord, IssueRejected,
    IssueRoomAccess, IssueSignals, Issues, parse_bot_issue_number, select_issue_attachments, set_issue_status,
)
from app.business.room_names import PERSONAL_ONLY
from app.business.room_routing import explicit_human_mentions, human_mentions_in_prose, mask_markdown_code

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
    service_id: str | None
    last_event_at: int | None
    created_at: datetime
    participants: Sequence[IssueRoomMember]


class IssueSourceEvent(Protocol):
    id: str
    network_id: str
    target: str
    source: str
    type: str
    payload: dict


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


class RequestAgent(Protocol):
    agent_name: str
    owner_email: str | None
    status: str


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
    def commit_copy(self) -> None: ...


class IssueDiscussionStore(Protocol):
    def room(self, name: str) -> LinkedIssueRoom | None: ...
    def authors(self, issue: IssueRecord) -> list[IssueAuthor]: ...
    def event(self, event_id: str) -> IssueSourceEvent | None: ...
    def copied(self, issue_key: str, event_id: str) -> dict | None: ...
    def append(self, issue: IssueRecord, author: IssueAuthor, text: str, file_ids: list[str],
               source_event_id: str | None) -> object: ...
    def comment_receipt(self, comment: object) -> dict: ...
    def discussion(self, issue: IssueRecord, rooms: list[LinkedIssueRoom], limit: int | None = None) -> list[dict]: ...
    def latest(self, rooms: list[LinkedIssueRoom]) -> dict[str, dict]: ...
    def sharing(self, issue: IssueRecord, person_email: str) -> SharingMode: ...
    def save_sharing(self, issue: IssueRecord, person_email: str, mode: SharingMode) -> None: ...
    def issued_shares(self) -> list[tuple[str, IssueRecord]]: ...
    def active_agents(self) -> list[RequestAgent]: ...
    def issue_for_room(self, room: LinkedIssueRoom, *, task_room: bool) -> IssueRecord | None: ...
    def stage_task_work_link(self, issue_id: str, room_name: str) -> None: ...
    def issue_by_id(self, issue_id: str) -> IssueRecord | None: ...
    def task_context(self, issue_id: str) -> tuple[IssueRecord | None, list[tuple[str, str]]]: ...
    def knowledge_references(self, ids: Sequence[str]) -> list[KnowledgeView]: ...
    def ordered_files(self, ids: Sequence[str]) -> list[FileView]: ...


class IssueRequestRight(Protocol):
    def can_request(self, agent: RequestAgent, email: str | None) -> RequestRight: ...


class IssueDiscussionAccess(IssueRoomAccess, IssueRequestRight, Protocol):
    def participant(self, kind: str, key: str) -> ParticipantFact | None: ...
    def public_room(self, room: LinkedIssueRoom) -> bool: ...
    def owner_name(self, email: str | None) -> str | None: ...
    def file_facts(self, ids: Sequence[str], reader: IssueAttachmentReader) -> list[tuple[FileView, bool]]: ...
    def knowledge_facts(self, ids: Sequence[str], reader: IssueAttachmentReader) -> list[tuple[KnowledgeView, bool]]: ...


class IssueWorkRooms(Protocol):
    def workspace_id(self) -> str: ...
    def event_write_allowed(self) -> bool: ...
    def stage_room(self, request: WorkRequest) -> str: ...
    def stage_post(self, room: str, request: WorkRequest, content: str, files: list[FileView]) -> Message: ...


class IssueDiscussionSignals(IssueSignals, Protocol):
    def result_shared(self, issue: IssueRecord, sharer: IssueAuthor, result_author: IssueAuthor, content: str) -> None: ...
    def participants_added(self, issue: IssueRecord, author: IssueAuthor, recipients: set[str]) -> None: ...


class IssueDiscussionPort(Protocol):
    def comment(self, key: str, author: IssueAuthor | None, reader: IssueAttachmentReader, draft: CommentDraft) -> CommentReceipt: ...
    def copy_linked_result(self, key: str, author: IssueAuthor | None, reader: IssueAttachmentReader,
                           event_id: str, draft: CommentDraft) -> CommentReceipt: ...
    def bot_comment(self, number: int | str | None, agent: str, text: str) -> IssueRecord: ...
    def link_room(self, key: str, reader: IssueAttachmentReader, room: str) -> None: ...
    def add_participants(self, key: str, author: IssueAuthor, entries: list[ParticipantEntry]) -> list[RosterEntry]: ...
    def remove_agent(self, key: str, entry: ParticipantEntry) -> None: ...
    def set_agent_sharing(self, key: str, person: IssueAuthor | None, mode: SharingMode) -> None: ...
    def read_discussion(self, key: str, reader: IssueAttachmentReader) -> IssueReadback: ...
    def stage_task_work_link(self, issue_id: str, room_name: str) -> None: ...
    def task_context(self, issue_id: str | None, knowledge_ids: Sequence[str]) -> str: ...
    def task_attachments(self, issue_id: str | None, file_ids: Sequence[str]) -> list[FileView]: ...

    def issue_for_room(self, room: LinkedIssueRoom | None) -> IssueRecord | None: ...
    def request_access(self, issue: IssueRecord, agent: RequestAgent | None, email: str | None) -> SharingMode: ...
    def shared_agents(self) -> set[str]: ...
    def people(self, issue: IssueRecord) -> set[str]: ...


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


def mentioned_issue_agents(text: str, candidates: Sequence[str]) -> list[str]:
    prose = re.sub(r"(?m:^>.*$)", "", mask_markdown_code(text))
    return human_mentions_in_prose(prose, list(candidates))


def issue_request_mentions(text: str, candidates: Sequence[str]) -> list[str]:
    # Issue comment and reply admission retain their original address syntax.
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
    def __init__(self, issues: Issues, discussion: IssueDiscussionStore, access: IssueRequestRight):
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
                 approvals: IssueApprovalStaging, rooms: IssueWorkRooms):
        super().__init__(issues, discussion, access)
        self.work = work
        self.attachments = attachments
        self.signals = signals
        self.approvals = approvals
        self.rooms = rooms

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

    def _visible_rooms(self, issue, reader):
        return [room for room in self.issues.linked_rooms(issue) if self.access.can_view_room(reader, room.name)]

    def _require_visible_room(self, reader, name):
        room = self.discussion.room(name)
        if room is None or not self.access.can_view_room(reader, name):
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
                member = self.issues.agent(source.removeprefix("openagents:"))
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
        visible, active, targets = [], [], []
        if human:
            visible = self._visible_rooms(issue, reader)
            roster = {person["source"] for person in self._roster(issue, visible)}
            active = sorted(member.agent_name for member in self.discussion.active_agents()
                            if f"openagents:{member.agent_name}" in roster)
            targets = issue_request_mentions(draft.content.strip(), active)
            if targets and issue.status == "closed":
                raise IssueRejected("conflict", "Reopen the issue before asking an agent to work")

        if draft.reply_to_event_id:
            event = self.discussion.event(draft.reply_to_event_id)
            if not human:
                raise IssueRejected("invalid", "Only human comments can reply to agent work")
            if not self._is_agent_result(event, visible):
                raise IssueRejected("missing", RESULT_NOT_FOUND)
            room = next(room for room in visible if event.target == f"channel/{room.name}")
            if room.status != "active" or room.service_id:
                raise IssueRejected("conflict", "This thread cannot receive replies")
            if not targets or not set(targets).issubset({member.agent_name for member in room.participants}):
                raise IssueRejected("invalid", "Mention an agent in the thread you are replying to")
            return targets, room, active

        candidates = [room for room in visible if targets and room.status == "active" and not room.service_id
                      and set(targets).issubset({member.agent_name for member in room.participants})]
        room = max(candidates, key=lambda room: (room.last_event_at or 0, room.created_at, room.name), default=None)
        return targets, room, active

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
            requested, reply_room, active = self._comment_targets(issue, reader, draft, human=human)
            targets = mentioned_issue_agents(content, active) if reply_room else requested
            content += self._comment_context(draft, reader, human)
            written = self.discussion.append(issue, author, content, files, draft.source_event_id)
            if human:
                self.signals.activity(issue, author, draft.content, "commented on")
            self._commit()
            receipt = self.discussion.comment_receipt(written)
        return self._dispatch_after_comment(issue, author, reader, content, files, targets, reply_room, receipt,
                                            requested=requested)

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
            event = self.discussion.event(event_id)
            if event and (event.target or "").startswith("channel/") and not self.access.can_view_room(reader, event.target[8:]):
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

    def _dispatch_after_comment(self, issue, author, reader, content, files, targets, reply_room, receipt, *, requested):
        permitted, warning = [], None
        # A reply may pass Issue admission with an address that Room treats as
        # unaddressed. Keep the Issue access check before posting it to Room.
        for name in sorted(targets or (requested if reply_room else ())):
            member = self.issues.agent(name)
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
            recipients = permitted
            if reply_room:
                # Quotes cannot select a recipient, but they can order the
                # recipients already chosen for the existing room.
                recipients = explicit_human_mentions(content, permitted) if targets else []
            request = WorkRequest("" if reply_room else issue.title, author, tuple(recipients), content)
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
            channel = self.discussion.room(room)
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
                  if not room.service_id and self.access.public_room(room)]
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
