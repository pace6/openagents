"""Issue and board operations, shared by the REST and agent tool entries."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Literal, Protocol

from app.business.access import Principal
from app.business.approvals import IssueApprovalStaging
from app.business.conversations import UnitOfWork
from app.business.notifications import NotificationStaging
from app.business.rooms import RoomRecord, RoomStore
from app.business.shared_facts import Access, Agents

TEAM_BOARD = "team"
TEAM_NAME = "Team issues"
ACTIVE_STATUSES = ("open", "in_progress", "verifying")
STATUSES = (*ACTIVE_STATUSES, "paused", "closed")
CARD_GAP = 1024

IssueError = Literal["missing", "forbidden", "invalid", "conflict", "sign_in"]


class IssueRejected(ValueError):
    def __init__(self, reason: IssueError, message: str):
        self.reason = reason
        super().__init__(message)


@dataclass(frozen=True)
class IssueViewer:
    email: str | None = None
    admin: bool = False


@dataclass(frozen=True)
class IssueAuthor:
    source: str
    name: str


def issue_author(email: str | None, display_name: str | None, source: str,
                 source_name: str | None = None) -> IssueAuthor | None:
    """The author of an issue write: the signed-in person (`email`), else the named source when it names a
    person or an agent; None for any other source."""
    if email:
        return IssueAuthor(f"human:{email}", display_name or email)
    if not source.startswith(("human:", "openagents:")) or not source.split(":", 1)[1].strip():
        return None
    return IssueAuthor(source, (source_name or "").strip() or source.split(":", 1)[1])


@dataclass(frozen=True)
class IssueKnowledgeFact:
    id: str
    active: bool
    readable: bool | None


class IssueFile(Protocol):
    id: str
    visibility: str


@dataclass(frozen=True)
class IssueFileFact:
    file: IssueFile
    active: bool
    readable: bool | None


@dataclass(frozen=True)
class CatalogBoard:
    id: str | None


@dataclass(frozen=True)
class IssueFilter:
    board: str | CatalogBoard | None = None
    status: str | None = None
    active: bool = False
    assignees: tuple[str, ...] = ()
    text: str = ""
    unassigned: bool = False


@dataclass(frozen=True)
class IssueListQuery:
    filters: IssueFilter
    offset: int
    limit: int
    kanban: bool = False
    bot_order: bool = False


@dataclass(frozen=True)
class IssueLaneQuery:
    filters: IssueFilter
    offset: int
    limit: int


@dataclass(frozen=True)
class IssuePage:
    issues: list[IssueRecord]
    next_offset: int | None
    next_in_column: dict[str, str]


@dataclass(frozen=True)
class IssueDraft:
    title: str
    description: str = ""
    board: str | None = None
    assignee: str | None = None
    knowledge_ids: tuple[str, ...] = ()
    file_ids: tuple[str, ...] = ()
    room_name: str | None = None


@dataclass(frozen=True)
class IssueChange:
    fields: frozenset[str]
    title: str | None = None
    description: str | None = None
    status: str | None = None
    board_id: str | None = None
    assignee: str | None = None
    due_date: date | None = None
    labels: list[str] | None = None
    knowledge_ids: list[str] | None = None
    file_ids: list[str] | None = None


@dataclass(frozen=True)
class CardMove:
    board: str
    status: str
    before: str | None


@dataclass(frozen=True)
class BotIssueChange:
    title: str
    description: str
    status: str
    board: str
    assignee: str
    create_board: bool


@dataclass(frozen=True)
class BotIssueDraft:
    title: str
    description: str
    board: str
    assignee: str
    create_board: bool
    room: str


@dataclass(frozen=True)
class BotIssueOpened:
    issue: IssueRecord
    board_name: str
    made_board: bool
    assignee_name: str | None


@dataclass(frozen=True)
class BotIssueUpdated:
    number: int
    title: str
    changes: tuple[str, ...]


class Boards(Protocol):
    # [DRIVEN-PORT]: Boards.get(board_id, *, lock)
    def get(self, board_id: str, *, lock: bool = False) -> BoardRecord | None:
        """Concept: named issue boards in a Workspace.
        Contract: finds a stored board of the Workspace by id, or None. With `lock` it locks the board
        until the unit of work ends.
        Not guaranteed: storage for Team issues, the default when an issue has no board id.
        """

    # [DRIVEN-PORT]: Boards.list()
    def list(self) -> list[BoardRecord]:
        """Concept: named issue boards in a Workspace.
        Contract: returns the Workspace's stored boards in creation and id order.
        """

    # [DRIVEN-PORT]: Boards.name_in_use(name, *, exclude)
    def name_in_use(self, name: str, *, exclude: str | None = None) -> bool:
        """Concept: named issue boards in a Workspace.
        Contract: checks case-insensitive name equality among the Workspace's boards, excluding the board
        being renamed.
        Not guaranteed: that the name stays free after the read.
        """

    # [DRIVEN-PORT]: Boards.lock_order(board)
    def lock_order(self, board: str) -> None:
        """Concept: named issue boards in a Workspace.
        Contract: takes the named board's order lock until the unit of work ends, which serializes
        card-order writes and board deletion on that board.
        """

    # [DRIVEN-PORT]: Boards.keep_destination(board_id)
    def keep_destination(self, board_id: str) -> str | None:
        """Concept: named issue boards in a Workspace.
        Contract: rereads a bot's destination board and keeps its key locked, shared, until the unit of
        work ends; returns its name, or None when it is gone.
        """

    # [DRIVEN-PORT]: Boards.new_id()
    def new_id(self) -> str:
        """Concept: named issue boards in a Workspace.
        Contract: supplies the identity for a board the bot will create.
        """

    # [DRIVEN-PORT]: Boards.create(name, creator, *, board_id)
    def create(self, name: str, creator: str, *, board_id: str | None = None) -> BoardRecord:
        """Concept: named issue boards in a Workspace.
        Contract: stages and flushes a new board in the unit of work, with the given id when supplied, and
        returns it.
        """

    # [DRIVEN-PORT]: Boards.rename(board, name)
    def rename(self, board: BoardRecord, name: str) -> None:
        """Concept: named issue boards in a Workspace.
        Contract: stages the new name on the loaded board, in the unit of work.
        """

    # [DRIVEN-PORT]: Boards.delete(board)
    def delete(self, board: BoardRecord) -> None:
        """Concept: named issue boards in a Workspace.
        Contract: stages the board's deletion in the same unit of work as any card moves.
        """


class Issues(Protocol):
    # [DRIVEN-PORT]: Issues.highest_number()
    def highest_number(self) -> int | None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: locks the Workspace until the unit of work ends and returns its highest existing issue
        number, or None.
        Not guaranteed: an issue number being reserved permanently after its issue is deleted.
        """

    # [DRIVEN-PORT]: Issues.share_workspace_key()
    def share_workspace_key(self) -> None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: takes a shared lock on the Workspace's key before an ordered write, until the unit of
        work ends.
        """

    # [DRIVEN-PORT]: Issues.create(number, author, draft, assignee_name, participants)
    def create(self, number: int, author: IssueAuthor, draft: IssueDraft, assignee_name: str | None,
               participants: list[dict]) -> IssueRecord:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: stages and flushes the issue with the number chosen by the operation, and returns it.
        """

    # [DRIVEN-PORT]: Issues.get(key, *, lock)
    def get(self, key: str | int, *, lock: bool = False) -> IssueRecord | None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: finds the issue of the Workspace by number (an integer or up to nine digits) or by id, or
        None. With `lock` it locks the issue for a write until the unit of work ends.
        """

    # [DRIVEN-PORT]: Issues.find(query, board_id)
    def find(self, query: IssueListQuery | IssueLaneQuery, board_id: str | None) -> IssuePage:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: returns the requested list or lane page with the next offset. A list pages by latest
        change then id, or by board, status, rank and id for a Kanban list; a lane query returns a page per
        status with the next card of each lane. No lock.
        """

    # [DRIVEN-PORT]: Issues.count(filters, board_id)
    def count(self, filters: IssueFilter, board_id: str | None) -> int:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: counts the Workspace's issues that match the supplied board and filters.
        """

    # [DRIVEN-PORT]: Issues.active_counts()
    def active_counts(self):
        """Concept: an issue, its rank, its room links and its comments.
        Contract: returns the count of the Workspace's active issues by board id.
        """

    # [DRIVEN-PORT]: Issues.board_version(board_id)
    def board_version(self, board_id: str | None) -> tuple[int, datetime | None]:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: returns the board's card count and its newest update time.
        """

    # [DRIVEN-PORT]: Issues.labels()
    def labels(self):
        """Concept: an issue, its rank, its room links and its comments.
        Contract: returns the stored label lists of the Workspace's issues, one per issue.
        """

    # [DRIVEN-PORT]: Issues.list_details(issue_ids)
    def list_details(self, issue_ids):
        """Concept: an issue, its rank, its room links and its comments.
        Contract: returns, for the issues in a list, the count of comments other than status changes and
        the names of the linked rooms that are not deleted.
        """

    # [DRIVEN-PORT]: Issues.linked_rooms(issue)
    def linked_rooms(self, issue):
        """Concept: an issue, its rank, its room links and its comments.
        Contract: returns the issue's existing room links.
        """

    # [DRIVEN-PORT]: Issues.stored_comments(issue, offset, limit)
    def stored_comments(self, issue, offset, limit):
        """Concept: an issue, its rank, its room links and its comments.
        Contract: reads the persisted comments and copies of results of the issue, newest first, for a
        bot's page.
        """

    # [DRIVEN-PORT]: Issues.board_cards(board_id)
    def board_cards(self, board_id: str):
        """Concept: an issue, its rank, its room links and its comments.
        Contract: locks the board's issues in id order until the unit of work ends, and returns them.
        """

    # [DRIVEN-PORT]: Issues.lane_ranks(issue, status)
    def lane_ranks(self, issue, status: str):
        """Concept: an issue, its rank, its room links and its comments.
        Contract: returns the id and rank of the other cards in the issue's board with that status, in rank
        order. No lock.
        """

    # [DRIVEN-PORT]: Issues.spread_lane(issue, status, positions)
    def spread_lane(self, issue, status: str, positions: list[tuple[str, int]]) -> None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: writes the given ranks only to cards still in that lane, preserving their activity times.
        """

    # [DRIVEN-PORT]: Issues.participant(person)
    def participant(self, person: str) -> PersonRecord | None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: finds a person who belongs to the Workspace by email, whatever its letter case, or by their
        user id, or None.
        """

    # [DRIVEN-PORT]: Issues.agent_author(agent)
    def agent_author(self, agent: str) -> IssueAuthor:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: returns the author and display name for the bot's issue receipt and activity; the agent's
        own name when it has no display name or is not a member.
        """

    # [DRIVEN-PORT]: Issues.link_room(issue, room, *, bot)
    def link_room(self, issue, room: str, *, bot: bool = False) -> None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: stages a link between the issue and the room and updates the issue's activity. The room
        is named by id, or by name in the Workspace when `bot`. It stages nothing when the room is not
        found.
        """

    # [DRIVEN-PORT]: Issues.append_comment(issue, author, text, kind)
    def append_comment(self, issue, author: IssueAuthor, text: str, kind: str) -> None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: records the comment and its activity together, in the unit of work.
        """

    # [DRIVEN-PORT]: Issues.save(issue)
    def save(self, issue) -> None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: stages the changed issue and rank in the same unit of work as its history and
        notifications.
        Not guaranteed: delivery of a live update.
        """

    # [DRIVEN-PORT]: Issues.room_is_shared(issue, room)
    def room_is_shared(self, issue, room) -> bool:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: reports whether another issue links the room.
        """

    # [DRIVEN-PORT]: Issues.touch(issue)
    def touch(self, issue) -> None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: updates the issue's activity time, in the unit of work.
        """

    # [DRIVEN-PORT]: Issues.delete(issue, retired_rooms, email)
    def delete(self, issue: IssueRecord, retired_rooms: list[RoomRecord], email: str | None) -> None:
        """Concept: an issue, its rank, its room links and its comments.
        Contract: writes the issue-deletion log line and stages removal of the issue before the operation
        commits. The database drops the issue's comments, room links and agent-sharing preferences with it.
        """


class IssueAttachments(Protocol):
    # [DRIVEN-PORT]: IssueAttachments.knowledge(ids, reader)
    def knowledge(self, ids: list[str], reader: Principal) -> list[IssueKnowledgeFact]:
        """Concept: files and Knowledge selected for an issue.
        Contract: returns a fact for each supplied id that exists in the Workspace, with its active status
        and the caller's readability. The adapter reads them through Knowledge's `selection`, on the
        caller's session.
        Not guaranteed: that a selected item exists, is active, or can be read.
        """

    # [DRIVEN-PORT]: IssueAttachments.files(ids, reader)
    def files(self, ids: list[str], reader: Principal) -> list[IssueFileFact]:
        """Concept: files and Knowledge selected for an issue.
        Contract: returns a fact for each supplied id that exists in the Workspace, with its active status
        and the caller's readability, read through `FileAccess.readable` with one held reader for the
        selection. Readability is not evaluated when the selection contains a missing or inactive item, nor
        after the first unreadable one.
        Not guaranteed: that a selected item exists, is active, or can be read.
        """

    # [DRIVEN-PORT]: IssueAttachments.may_share_file(file, reader)
    def may_share_file(self, file: IssueFile, reader: Principal) -> bool:
        """Concept: files and Knowledge selected for an issue.
        Contract: reports whether the caller may share the selected file, through `FileAccess.manageable`
        with a reader that is not held, which reads the caller's group memberships again.
        """

    # [DRIVEN-PORT]: IssueAttachments.make_public(file)
    def make_public(self, file: IssueFile) -> None:
        """Concept: files and Knowledge selected for an issue.
        Contract: stages the file's visibility as public through `FileRecords.make_public`, in the caller's
        unit of work.
        """


def select_issue_attachments(attachments: IssueAttachments, knowledge_ids, file_ids, reader: Principal):
    knowledge_ids, file_ids = list(dict.fromkeys(knowledge_ids)), list(dict.fromkeys(file_ids))
    if knowledge_ids:
        knowledge = attachments.knowledge(knowledge_ids, reader)
        if len(knowledge) != len(knowledge_ids) or any(not fact.active or not fact.readable for fact in knowledge):
            raise IssueRejected("missing", "Selected knowledge is unavailable")
    if file_ids:
        files = attachments.files(file_ids, reader)
        if len(files) != len(file_ids) or any(not fact.active or not fact.readable for fact in files):
            raise IssueRejected("missing", "Selected file is unavailable")
        for fact in files:
            if fact.file.visibility not in ("public", "workspace", "team"):
                if not attachments.may_share_file(fact.file, reader):
                    raise IssueRejected("forbidden", "You cannot share this attachment with the issue")
                attachments.make_public(fact.file)
    return knowledge_ids, file_ids


class IssueBridges(Protocol):
    # [DRIVEN-PORT]: IssueBridges.cancel_workflow(room)
    def cancel_workflow(self, room: RoomRecord) -> None:
        """Concept: workflow cancellation on room retirement.
        Contract: stages and flushes the cancellation in the caller's unit of work: running and paused runs
        of the retired work room in the Workspace become cancelled. The Workflow slice replaces the bridge
        with Workflow's port.
        Not guaranteed: an update to a live subscriber.
        """


class IssueSignals(Protocol):
    # [DRIVEN-PORT]: IssueSignals.status_changed(issue, author, status)
    def status_changed(self, issue, author: IssueAuthor, status: str) -> None:
        """Concept: an issue's in-app notifications.
        Contract: stages notifications of the old and new status for the people following the issue, in
        the issue's unit of work. The actor and people without Workspace membership are excluded.
        Not guaranteed: device push for an issue notification.
        """

    # [DRIVEN-PORT]: IssueSignals.assigned(issue, author)
    def assigned(self, issue, author: IssueAuthor) -> None:
        """Concept: an issue's in-app notifications.
        Contract: stages the new assignee's notification, in the issue's unit of work. The actor and people
        without Workspace membership are excluded.
        Not guaranteed: device push for an issue notification.
        """

    # [DRIVEN-PORT]: IssueSignals.mentioned(issue, author)
    def mentioned(self, issue, author: IssueAuthor) -> None:
        """Concept: an issue's in-app notifications.
        Contract: stages notifications for people mentioned in the issue description, in the issue's unit
        of work. The actor and people without Workspace membership are excluded.
        Not guaranteed: device push for an issue notification.
        """

    # [DRIVEN-PORT]: IssueSignals.activity(issue, author, content, activity)
    def activity(self, issue, author: IssueAuthor, content: str, activity: str | None = None) -> None:
        """Concept: an issue's in-app notifications.
        Contract: stages notifications for people mentioned in the supplied text and, when the caller
        supplies an activity, for followers, in the issue's unit of work. It updates an existing unread
        issue notification when there is one. The actor and people without Workspace membership are
        excluded.
        Not guaranteed: device push for an issue notification.
        """


class IssuesPort(Protocol):
    # [DRIVING-PORT]: IssuesPort.search_issues(query, *, sign_in_required)
    def search_issues(self, query: IssueListQuery | IssueLaneQuery, *, sign_in_required: bool = False) -> IssuePage:
        """Use case: I4.1, I4.2.
        Concept: the Workspace's issues, as a list or as the lanes of a board.
        Contract: returns the page of issues that match the query: a list on all boards or a named board,
        or a page per status of a Kanban board with the next card in each lane. A list filters by status
        and assignee and matches title and description case-insensitively as literal text; it pages by
        latest change, then id, and a Kanban page by board, status, rank and id. It opens no unit of work.
        It refuses an unknown board ("missing"), checked first, and a request for the caller's own
        assignments without sign-in ("sign_in").
        """

    # [DRIVING-PORT]: IssuesPort.count_issues(filters)
    def count_issues(self, filters: IssueFilter) -> int:
        """Use case: I4.1.
        Concept: the Workspace's issues.
        Contract: returns the count of issues that match the filters. It opens no unit of work. It refuses
        an unknown board ("missing").
        """

    # [DRIVING-PORT]: IssuesPort.list_details(issue_ids)
    def list_details(self, issue_ids):
        """Use case: I4.1.
        Concept: the Workspace's issues.
        Contract: returns, for the listed issues, the counts of comments other than status changes and the
        names of their linked rooms that are not deleted. It opens no unit of work.
        """

    # [DRIVING-PORT]: IssuesPort.read_issue_record(key)
    def read_issue_record(self, key: str | int):
        """Use case: I4.1.
        Concept: one issue.
        Contract: returns the issue by its number or id, without a lock. It opens no unit of work. It
        refuses a missing issue ("missing").
        """

    # [DRIVING-PORT]: IssuesPort.stored_comments(issue, offset, limit)
    def stored_comments(self, issue, offset: int, limit: int):
        """Use case: I4.1.
        Concept: an issue's persisted comments, for a bot's page.
        Contract: returns the issue's persisted comments and copies of results, newest first, by offset and
        limit. It opens no unit of work.
        """

    # [DRIVING-PORT]: IssuesPort.list_boards()
    def list_boards(self):
        """Use case: I4.3.
        Concept: the Workspace's issue boards.
        Contract: returns the stored boards in creation order, with the count of active issues by board id.
        It opens no unit of work.
        """

    # [DRIVING-PORT]: IssuesPort.board_catalog()
    def board_catalog(self):
        """Use case: I4.1.
        Concept: the Workspace's issue boards.
        Contract: returns the stored boards in creation order. It opens no unit of work.
        """

    # [DRIVING-PORT]: IssuesPort.person_address(person)
    def person_address(self, person: str) -> str | None:
        """Use case: I4.1.
        Concept: a person an issue may be given to.
        Contract: returns the address (`human:<email>`) of the Workspace member with this user id or email,
        or None. It opens no unit of work.
        """

    # [DRIVING-PORT]: IssuesPort.board_version(board)
    def board_version(self, board: str):
        """Use case: I4.2.
        Concept: a board's version.
        Contract: returns the board's card count and newest update time. It opens no unit of work. It
        refuses an unknown board ("missing").
        """

    # [DRIVING-PORT]: IssuesPort.list_labels()
    def list_labels(self) -> list[str]:
        """Use case: I4.4.
        Concept: the labels in use on the Workspace's issues.
        Contract: returns the labels, one spelling per case-insensitive name, in name order. It opens no
        unit of work.
        """

    # [DRIVING-PORT]: IssuesPort.create_board(viewer, name)
    def create_board(self, viewer: IssueViewer, name: str):
        """Use case: I1.3.
        Concept: a named issue board.
        Contract: in one unit of work, creates the board with the normalized name (trimmed, inner
        whitespace collapsed), owned by the viewer, and commits; returns it. It refuses a viewer who is not
        signed in ("forbidden"), and the reserved name Team issues or a case-insensitive duplicate
        ("conflict"); Boundary refuses a blank name or one longer than 60 characters (422). The default
        board, Team issues, has no board record to rename or delete.
        """

    # [DRIVING-PORT]: IssuesPort.rename_board(viewer, board_id, name)
    def rename_board(self, viewer: IssueViewer, board_id: str, name: str):
        """Use case: I1.4.
        Concept: a named issue board.
        Contract: in one unit of work, locks the board, renames it and commits; returns it. It refuses a
        missing board ("missing"), a viewer who is neither its creator nor an administrator ("forbidden"),
        and the reserved name or a duplicate ("conflict").
        """

    # [DRIVING-PORT]: IssuesPort.delete_board(viewer, board_id)
    def delete_board(self, viewer: IssueViewer, board_id: str) -> int:
        """Use case: I1.5.
        Concept: a named issue board.
        Contract: in one unit of work, locks the board's order, then the board and its cards, moves the
        cards to Team issues with their ranks cleared and their numbers unchanged, deletes the board and
        commits. It returns the count
        of cards moved. It refuses a missing board ("missing") and a viewer who is neither its creator nor
        an administrator ("forbidden").
        """

    # [DRIVING-PORT]: IssuesPort.open_issue(author, draft, reader)
    def open_issue(self, author: IssueAuthor, draft: IssueDraft, reader: Principal):
        """Use case: I1.1.
        Concept: a new issue, on its own or linked to a room.
        Contract: in one unit of work, checks the requested room first, then the assignee, the attachments
        and the board, locks the Workspace and assigns the next issue number (from 1), and commits the
        issue, its room link, the attachment visibility changes and its first notifications together.
        Attachments are checked Knowledge first, then every file's existence, active status and
        readability, then the caller's right to share each file not yet visible to the Workspace, whose
        change to public is staged; a file already visible needs no share check. It refuses a room that is
        missing, deleted or hidden, a missing board, and a missing, inactive or unreadable attachment
        ("missing"); an assignee who is an agent or not a Workspace member ("invalid"); and a private
        attachment the caller may not share ("forbidden").
        """

    # [DRIVING-PORT]: IssuesPort.update_issue(key, author, actor, change, reader)
    def update_issue(self, key: str, author: IssueAuthor | None, actor: IssueViewer, change: IssueChange,
                     reader: Principal | None):
        """Use case: I3.2.
        Concept: a change to an issue's status, assignee, due date, board, title or description.
        Contract: in one unit of work, locks the issue, applies the change with its history comments and
        notifications, and commits. A status change records the old and new status and notifies the
        issue's followers; a board or label change adds its activity comment. Attachments are checked as
        open_issue checks them. A missing issue is refused before an invalid source. It refuses a missing
        issue, a missing board and a missing, inactive or
        unreadable attachment ("missing"); a due date change by anyone but the signed-in creator or an
        administrator, an assignee change by anyone but an administrator, the creator, the current
        assignee or the owner of the current agent assignee, and a private attachment the
        caller may not share ("forbidden"); and an assignee who is an agent or not a member ("invalid").
        """

    # [DRIVING-PORT]: IssuesPort.move_card(key, author, move)
    def move_card(self, key: str, author: IssueAuthor | None, move: CardMove):
        """Use case: I4.5.
        Concept: a card's place within a board.
        Contract: in one unit of work, takes the Workspace key and the board's order lock, locks the card,
        writes its new rank with any status history and notifications, and commits. When the gap between
        adjacent cards has run out, it spaces the remaining cards of the lane without changing their
        activity times or touching cards that left the lane. Every move, within one lane too, requires the
        source board the request names to still match. A board or status change clears a stored rank; the
        default rank of an untouched card puts newer issue numbers first. It refuses a missing card
        ("missing"), and a source board that changed or a destination anchor that is not in the lane
        ("conflict"), both before an invalid source.
        """

    # [DRIVING-PORT]: IssuesPort.delete_issue(key, viewer)
    def delete_issue(self, key: str, viewer: IssueViewer) -> None:
        """Use case: I1.2.
        Concept: deleting an issue by its number or id.
        Contract: in one unit of work, locks the issue, retires the linked rooms that are its own work
        rooms (named issue-work-…) and no other issue links, cancels their workflows, expires their pending
        approvals, dismisses the issue's and the retired rooms' notifications, deletes the issue and
        commits; shared and other linked rooms stay. The database drops the issue's comments, room links
        and agent-sharing preferences and clears links from tasks. It refuses a
        missing issue ("missing") and a viewer who is neither its creator nor an administrator
        ("forbidden").
        """

    # [DRIVING-PORT]: IssuesPort.bot_open_issue(agent, asker, draft)
    def bot_open_issue(self, agent: str, asker: str, draft: BotIssueDraft) -> BotIssueOpened:
        """Use case: I1.1.
        Concept: an issue a bot opens with its tool.
        Contract: in one unit of work, creates the issue as the agent with the next number, on the named
        board (created when asked), links the named room when it exists, notifies the assignee and commits.
        It returns the issue with its board's name, whether the board was made and the assignee's name. It
        refuses a missing title and an assignee who is not a person of the team ("invalid"), and an unknown
        board when creation was not asked ("missing").
        """

    # [DRIVING-PORT]: IssuesPort.bot_update_issue(agent, asker, number, change)
    def bot_update_issue(self, agent: str, asker: str, number: int | str | None, change: BotIssueChange) -> BotIssueUpdated:
        """Use case: I3.2.
        Concept: a change a bot makes to an issue with its tool.
        Contract: in one unit of work, takes the Workspace key and the destination board's order lock,
        locks the issue, applies the board, assignee, title, description and status changes with their
        history and notifications, and commits; returns what changed. A change that changes nothing rolls
        back and returns an empty receipt. It refuses a missing or invalid number and an invalid status or
        assignee ("invalid"), an unknown or deleted board and an unknown issue ("missing"), and a
        reassignment when neither the bot nor the asker is the creator or the current assignee
        ("forbidden").
        """


def parse_bot_issue_number(value: int | str | None) -> int | None:
    if isinstance(value, str) and value.strip().lstrip("#").isdigit():
        return int(value.strip().lstrip("#"))
    return value if type(value) is int else None


def normalized_board_name(name: str) -> str:
    return " ".join(name.split())


def may_manage_board(viewer: IssueViewer, board) -> bool:
    return bool(viewer.email and (f"human:{viewer.email}".lower() == board.created_by.lower() or viewer.admin))


def may_delete_issue(viewer: IssueViewer, issue) -> bool:
    return bool(viewer.email and (f"human:{viewer.email}" == issue.created_by.lower() or viewer.admin))


class RankedIssue(Protocol):
    status: str
    board_id: str | None
    kanban_position: int | None


class IssueRecord(RankedIssue, Protocol):
    id: str
    workspace_id: str
    number: int | None
    title: str
    description: str
    created_by: str
    created_by_name: str | None
    assignee: str | None
    assignee_name: str | None
    due_date: date | None
    labels: list[str]
    participants: list[dict]
    knowledge_ids: list[str]
    file_ids: list[str]
    updated_at: datetime


class BoardRecord(Protocol):
    id: str
    name: str
    created_by: str


class PersonRecord(Protocol):
    email: str
    display_name: str | None


def set_issue_status(issue: RankedIssue, status: str) -> None:
    if issue.status != status:
        issue.status = status
        issue.kanban_position = None


def place_issue_on_board(issue: RankedIssue, board_id: str | None) -> None:
    if issue.board_id != board_id:
        issue.board_id = board_id
        issue.kanban_position = None


def issue_rank(left: int | None, right: int | None) -> int:
    if left is not None and right is not None:
        return (left + right) // 2
    return right - CARD_GAP if right is not None else (left or 0) + CARD_GAP


class IssueOperations:
    def __init__(self, work: UnitOfWork, issues: Issues, boards: Boards, signals: IssueSignals,
                 attachments: IssueAttachments, rooms: RoomStore, bridges: IssueBridges, room_access: Access,
                 approvals: IssueApprovalStaging, notifications: NotificationStaging, agents: Agents):
        self.work = work
        self.issues = issues
        self.boards = boards
        self.signals = signals
        self.attachments = attachments
        self.rooms = rooms
        self.bridges = bridges
        self.room_access = room_access
        self.approvals = approvals
        self.notifications = notifications
        self.agents = agents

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

    def _board(self, key, *, lock=False):
        board = self.boards.get(key, lock=lock)
        if board is None:
            raise IssueRejected("missing", "Issue board not found")
        return board

    def _board_id(self, key):
        if isinstance(key, CatalogBoard):
            return key.id
        return self._board(key).id if key and key != TEAM_BOARD else None

    def search_issues(self, query, *, sign_in_required=False):
        board_id = self._board_id(query.filters.board)
        if sign_in_required:
            raise IssueRejected("sign_in", "Sign in to view issues assigned to you")
        return self.issues.find(query, board_id)

    def count_issues(self, filters):
        return self.issues.count(filters, self._board_id(filters.board))

    def list_details(self, issue_ids):
        return self.issues.list_details(issue_ids)

    def read_issue_record(self, key):
        return self._issue(key)

    def stored_comments(self, issue, offset, limit):
        return self.issues.stored_comments(issue, offset, limit)

    def board_catalog(self):
        return self.boards.list()

    def person_address(self, person):
        member = self.issues.participant(person)
        return f"human:{member.email.lower()}" if member is not None else None

    def list_boards(self):
        counts = self.issues.active_counts()
        return self.boards.list(), counts

    def board_version(self, board):
        return self.issues.board_version(self._board_id(board))

    def list_labels(self):
        labels = {}
        for values in self.issues.labels():
            for value in values or []:
                labels.setdefault(value.casefold(), value)
        return sorted(labels.values(), key=str.casefold)

    def _ensure_board_name(self, name, exclude=None):
        if name.casefold() == TEAM_NAME.casefold() or self.boards.name_in_use(name, exclude=exclude):
            raise IssueRejected("conflict", "A board with this name already exists")

    def create_board(self, viewer, name):
        with self._transaction():
            if not viewer.email:
                raise IssueRejected("forbidden", "Sign in to create an issue board")
            name = normalized_board_name(name)
            self._ensure_board_name(name)
            board = self.boards.create(name, f"human:{viewer.email.lower()}")
            self._commit()
            return board

    def _require_board_manager(self, viewer, board):
        if not may_manage_board(viewer, board):
            raise IssueRejected("forbidden", "Only the person who created this board or a workspace admin can change it")

    def rename_board(self, viewer, board_id, name):
        with self._transaction():
            board = self._board(board_id, lock=True)
            self._require_board_manager(viewer, board)
            name = normalized_board_name(name)
            self._ensure_board_name(name, board.id)
            self.boards.rename(board, name)
            self._commit()
            return board

    def delete_board(self, viewer, board_id):
        with self._transaction():
            self.boards.lock_order(board_id)
            board = self._board(board_id, lock=True)
            self._require_board_manager(viewer, board)
            cards = list(self.issues.board_cards(board.id))
            for issue in cards:
                place_issue_on_board(issue, None)
                self.issues.save(issue)
            self.boards.delete(board)
            self._commit()
            return len(cards)

    def _assignee(self, assignee):
        if not assignee:
            return None, None
        kind, _, identifier = assignee.partition(":")
        if kind != "human":
            raise IssueRejected("invalid", "Issue assignees must be human workspace members. Mention an agent in the discussion to request work.")
        member = self.issues.participant(identifier)
        if member is None:
            raise IssueRejected("invalid", "Choose a workspace member")
        return f"human:{member.email.lower()}", member.display_name or identifier

    def open_issue(self, author, draft, reader):
        with self._transaction():
            room = None
            if draft.room_name:
                room = self.rooms.room(draft.room_name)
                if room is None or room.status in (None, "deleted") or not self.room_access.can_view_room(reader, room):
                    raise IssueRejected("missing", "Thread not found")
            assignee, name = self._assignee(draft.assignee)
            knowledge, files = select_issue_attachments(self.attachments, draft.knowledge_ids, draft.file_ids, reader)
            number = (self.issues.highest_number() or 0) + 1
            issue = self.issues.create(
                number, author, IssueDraft(draft.title, draft.description.strip(), self._board_id(draft.board), assignee,
                                           tuple(knowledge), tuple(files)),
                name, [{"source": assignee, "name": name}] if assignee else [],
            )
            if room:
                self.issues.link_room(issue, str(room.id))
            if author.source.startswith("human:"):
                self.signals.mentioned(issue, author)
            if assignee:
                self.signals.assigned(issue, author)
            self._commit()
            return issue

    def _lock_issue_for_ordered_write(self, key, destination):
        self.issues.share_workspace_key()
        if destination is not None:
            self.boards.lock_order(destination)
        return self._issue(key, lock=True)

    def _require_author(self, author):
        if author is None:
            raise IssueRejected("invalid", "Source must identify a human or agent")

    def _assign(self, issue, author, assignee, name):
        if assignee:
            roster = {p["source"]: p for p in issue.participants or []}
            roster[assignee] = {"source": assignee, "name": name}
            issue.participants = list(roster.values())
        issue.assignee, issue.assignee_name = assignee, name
        self.issues.append_comment(issue, author, f"assigned this issue to {name}" if name else "removed the assignment", "activity")
        if assignee:
            self.signals.assigned(issue, author)

    def _move_to_board(self, issue, author, board_id, board_name):
        place_issue_on_board(issue, board_id)
        self.issues.append_comment(issue, author, f"moved this issue to {board_name}", "activity")

    def _change_status(self, issue, author, status):
        if status != issue.status:
            self.issues.append_comment(issue, author, f"{issue.status} → {status}", "status")
            self.signals.status_changed(issue, author, status)
            set_issue_status(issue, status)

    def update_issue(self, key, author, actor, change, reader):
        with self._transaction():
            destination = (change.board_id or TEAM_BOARD) if "board_id" in change.fields else None
            issue = self._lock_issue_for_ordered_write(key, destination)
            self._require_author(author)
            self._apply_issue_change(issue, author, actor, change, reader)
            self.issues.save(issue)
            self._commit()
            return issue

    def _apply_issue_change(self, issue, author, actor, change, reader):
        if "due_date" in change.fields:
            if not actor.email or (not actor.admin and f"human:{actor.email}".lower() != issue.created_by.lower()):
                raise IssueRejected("forbidden", "Only the person who opened this issue or a workspace admin can change its due date")
            if change.due_date != issue.due_date:
                issue.due_date = change.due_date
                self.issues.append_comment(issue, author, change.due_date.isoformat() if change.due_date else "", "due_date")
        if "assignee" in change.fields and change.assignee != issue.assignee:
            owner = None
            if (issue.assignee or "").startswith("openagents:"):
                member = self.agents.agent(issue.assignee.split(":", 1)[1])
                if member is not None:
                    owner = f"human:{member.owner_email}"
            if not (actor.admin or author.source in (issue.created_by, issue.assignee) or
                    (owner is not None and author.source == owner)):
                raise IssueRejected("forbidden", "You do not have permission to reassign this issue")
            self._assign(issue, author, *self._assignee(change.assignee))
        if change.knowledge_ids is not None or change.file_ids is not None:
            knowledge, files = select_issue_attachments(
                self.attachments, change.knowledge_ids or [], change.file_ids or [], reader,
            )
            if change.knowledge_ids is not None:
                issue.knowledge_ids = knowledge
            if change.file_ids is not None:
                issue.file_ids = files
        if change.labels is not None and change.labels != issue.labels:
            issue.labels = change.labels
            self.issues.append_comment(issue, author, "updated labels: " + (", ".join(change.labels) or "none"), "activity")
        if "board_id" in change.fields:
            board_id = self._board_id(change.board_id)
            if board_id != issue.board_id:
                board_name = self.boards.get(board_id).name if board_id else TEAM_NAME
                self._move_to_board(issue, author, board_id, board_name)
        if change.title is not None:
            issue.title = change.title
        if change.description is not None:
            issue.description = change.description.strip()
        if change.status is not None:
            self._change_status(issue, author, change.status)

    def move_card(self, key, author, move):
        with self._transaction():
            issue = self._lock_issue_for_ordered_write(key, move.board)
            if (issue.board_id or TEAM_BOARD) != move.board:
                raise IssueRejected("conflict", "The issue has moved to another board")
            self._require_author(author)
            self._place_card(issue, author, move)
            self.issues.save(issue)
            self._commit()
            return issue

    def _place_card(self, issue, author, move):
        column = self.issues.lane_ranks(issue, move.status)
        index = len(column) if move.before is None else next((i for i, (key, _) in enumerate(column) if key == move.before), -1)
        if index < 0:
            raise IssueRejected("conflict", "The destination card is no longer in this column")
        left = column[index - 1][1] if index else None
        right = column[index][1] if index < len(column) else None
        if left is not None and right is not None and right - left < 2:
            self.issues.spread_lane(issue, move.status, [(key, (i + 1) * CARD_GAP) for i, (key, _) in enumerate(column)])
            left, right = index * CARD_GAP, (index + 1) * CARD_GAP
        self._change_status(issue, author, move.status)
        issue.kanban_position = issue_rank(left, right)

    def delete_issue(self, key, viewer):
        with self._transaction():
            issue = self._issue(key, lock=True)
            if not may_delete_issue(viewer, issue):
                raise IssueRejected("forbidden", "Only the person who opened this issue or a workspace admin can delete it")
            now = datetime.now(timezone.utc)
            retired = []
            for room in self.issues.linked_rooms(issue):
                if room.name.startswith("issue-work-") and not self.issues.room_is_shared(issue, room):
                    self.rooms.retire(room)
                    self.bridges.cancel_workflow(room)
                    retired.append(room)
            retired_names = [room.name for room in retired]
            if retired:
                self.approvals.expire_room_approvals(issue.workspace_id, retired_names, now)
            self.notifications.dismiss_issue(issue.workspace_id, issue.id, retired_names)
            self.issues.delete(issue, retired, viewer.email)
            self._commit()


    def _bot_assignee(self, wanted, asker, alternative):
        person = asker.removeprefix("human:") if wanted.casefold() == "asker" and asker.startswith("human:") else wanted.removeprefix("human:")
        try:
            return self._assignee(f"human:{person}")
        except IssueRejected:
            pass
        raise IssueRejected(
            "invalid",
            f'"{wanted}" is not a person of this team. Use "asker", a team member\'s id (workspace_list_people) or email, or {alternative}.',
        )

    def _bot_board(self, name):
        return next((board for board in self.boards.list() if board.name.casefold() == name.casefold()), None)

    def _bot_board_creator(self, agent, author):
        member = self.agents.agent(agent)
        owner = (member.owner_email or "").strip().lower() if member else ""
        return f"human:{owner}" if owner else author.source

    def bot_open_issue(self, agent, asker, draft):
        if not draft.title:
            raise IssueRejected("invalid", "An issue needs a title.")
        with self._transaction():
            author = self.issues.agent_author(agent)
            assignee, name = self._bot_assignee(draft.assignee, asker, "leave assignee out") if draft.assignee else (None, None)
            board_id, board_name, made = None, TEAM_NAME, False
            if draft.board and draft.board.casefold() not in (TEAM_NAME.casefold(), TEAM_BOARD):
                board = self._bot_board(draft.board)
                if board is None:
                    if not draft.create_board:
                        raise IssueRejected("missing", f'No board is named "{draft.board}". List the boards, or call again with create_board true.')
                    board = self.boards.create(draft.board[:120], self._bot_board_creator(agent, author))
                    made = True
                board_id, board_name = board.id, board.name
            number = (self.issues.highest_number() or 0) + 1
            roster = [{"source": author.source, "name": author.name}]
            if assignee:
                roster.append({"source": assignee, "name": name})
            issue = self.issues.create(
                number, author, IssueDraft(draft.title[:240], draft.description[:50000], board_id, assignee), name, roster,
            )
            if draft.room:
                self.issues.link_room(issue, draft.room, bot=True)
            if assignee:
                self.signals.assigned(issue, author)
            self.issues.touch(issue)
            self._commit()
            return BotIssueOpened(issue, board_name, made, name)

    def bot_update_issue(self, agent, asker, number, change):
        with self._transaction():
            self.issues.share_workspace_key()
            board_id, board_label, create = None, TEAM_NAME, False
            if change.board:
                if change.board.casefold() not in (TEAM_NAME.casefold(), TEAM_BOARD):
                    board = self._bot_board(change.board)
                    if board is None and not change.create_board:
                        raise IssueRejected("missing", f'No board is named "{change.board}". List the boards, or call again with create_board true.')
                    create = board is None
                    board_id, board_label = (
                        (self.boards.new_id(), change.board[:120]) if create else (board.id, board.name)
                    )
                self.boards.lock_order(board_id or TEAM_BOARD)
                if board_id and not create:
                    board_label = self.boards.keep_destination(board_id)
                    if board_label is None:
                        raise IssueRejected("missing", f'The board "{change.board}" was deleted. List the boards again.')
            number = parse_bot_issue_number(number)
            if number is None:
                raise IssueRejected("invalid", "Name the issue by its number (12 for #12).")
            issue = self.issues.get(number, lock=True)
            if issue is None:
                raise IssueRejected("missing", f"There is no issue #{number}. List the issues to find its number.")
            author = self.issues.agent_author(agent)
            changes = []
            if change.status and change.status not in STATUSES:
                raise IssueRejected("invalid", "status is one of open, in_progress, paused, verifying, closed.")
            assignee = name = None
            if change.assignee:
                asked_by = asker.lower() if asker.startswith("human:") else ""
                allowed = {author.source, asked_by} - {""}
                if not allowed & {(issue.created_by or "").lower(), (issue.assignee or "").lower()}:
                    raise IssueRejected("forbidden", f"Only whoever opened #{number} or has it now may give it to someone else.")
                if change.assignee.casefold() != "none":
                    assignee, name = self._bot_assignee(change.assignee, asker, '"none"')
            if change.board:
                if create:
                    self.boards.create(board_label, self._bot_board_creator(agent, author), board_id=board_id)
                if board_id != issue.board_id:
                    self._move_to_board(issue, author, board_id, board_label)
                    changes.append(f'moved to "{board_label}"')
            if change.assignee and assignee != issue.assignee:
                self._assign(issue, author, assignee, name)
                changes.append(f"given to {name}" if name else "given to no one")
            if change.title and change.title != issue.title:
                issue.title = change.title[:240]
                changes.append(f'renamed "{issue.title}"')
            if change.description and change.description != (issue.description or ""):
                issue.description = change.description[:50000]
                changes.append("description rewritten")
            if change.status and change.status != issue.status:
                changes.append(f"{issue.status} → {change.status}")
                self._change_status(issue, author, change.status)
            if not changes:
                title = issue.title
                self.work.rollback()
                return BotIssueUpdated(number, title, ())
            self.issues.touch(issue)
            self.issues.save(issue)
            self._commit()
            return BotIssueUpdated(number, issue.title, tuple(changes))
