"""Issue and board operations, shared by the REST and agent tool entries."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Literal, Protocol

from app.business.conversations import UnitOfWork
from app.business.rooms import Room, Rooms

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


@dataclass(frozen=True)
class IssueAttachmentReader:
    kind: Literal["human", "agent", "machine"]
    email: str | None = None
    role: str | None = None
    agent_name: str | None = None
    owner_email: str | None = None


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
    room: str | None = None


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
    def get(self, board_id: str, *, lock: bool = False) -> BoardRecord | None: ...
    def list(self) -> list[BoardRecord]: ...
    def name_in_use(self, name: str, *, exclude: str | None = None) -> bool: ...
    def lock_order(self, board: str) -> None: ...
    def keep_destination(self, board_id: str) -> str | None: ...
    def new_id(self) -> str: ...
    def create(self, name: str, creator: str, *, board_id: str | None = None) -> BoardRecord: ...
    def rename(self, board: BoardRecord, name: str) -> None: ...
    def delete(self, board: BoardRecord) -> None: ...


class Issues(Protocol):
    def highest_number(self) -> int | None: ...
    def share_workspace_key(self) -> None: ...
    def create(self, number: int, author: IssueAuthor, draft: IssueDraft, assignee_name: str | None,
               participants: list[dict]) -> IssueRecord: ...
    def get(self, key: str | int, *, lock: bool = False) -> IssueRecord | None: ...
    def find(self, query: IssueListQuery | IssueLaneQuery, board_id: str | None) -> IssuePage: ...
    def count(self, filters: IssueFilter, board_id: str | None) -> int: ...
    def active_counts(self): ...
    def board_version(self, board_id: str | None) -> tuple[int, datetime | None]: ...
    def labels(self): ...
    def list_details(self, issue_ids): ...
    def linked_rooms(self, issue): ...
    def discussion(self, issue, rooms): ...
    def participants(self, issue, rooms): ...
    def stored_comments(self, issue, offset, limit): ...
    def board_cards(self, board_id: str): ...
    def lane_ranks(self, issue, status: str): ...
    def spread_lane(self, issue, status: str, positions: list[tuple[str, int]]) -> None: ...
    def participant(self, email: str) -> PersonRecord | None: ...
    def agent(self, name: str) -> AgentRecord | None: ...
    def agent_author(self, agent: str) -> IssueAuthor: ...
    def link_room(self, issue, room: str, *, bot: bool = False) -> None: ...
    def append_comment(self, issue, author: IssueAuthor, text: str, kind: str) -> None: ...
    def save(self, issue) -> None: ...
    def room_is_shared(self, issue, room) -> bool: ...
    def touch(self, issue) -> None: ...
    def delete(self, issue: IssueRecord, retired_rooms: list[Room], email: str | None) -> None: ...


class IssueAttachments(Protocol):
    def knowledge(self, ids: list[str], reader: IssueAttachmentReader) -> list[IssueKnowledgeFact]: ...
    def files(self, ids: list[str], reader: IssueAttachmentReader) -> list[IssueFileFact]: ...
    def may_share_file(self, file: IssueFile, reader: IssueAttachmentReader) -> bool: ...
    def make_public(self, file: IssueFile) -> None: ...


class IssueBridges(Protocol):
    def discussion_approvals(self, rooms: list[Room]): ...
    def cancel_workflow(self, room: Room) -> None: ...
    def expire_approvals(self, rooms: list[Room], when: datetime) -> None: ...
    def dismiss_notifications(self, issue: IssueRecord, rooms: list[Room]) -> None: ...


class IssueSignals(Protocol):
    def status_changed(self, issue, author: IssueAuthor, status: str) -> None: ...
    def assigned(self, issue, author: IssueAuthor) -> None: ...
    def mentioned(self, issue, author: IssueAuthor) -> None: ...
    def activity(self, issue, author: IssueAuthor, content: str, activity: str | None = None) -> None: ...


class IssuesPort(Protocol):
    def search_issues(self, query: IssueListQuery | IssueLaneQuery, *, sign_in_required: bool = False) -> IssuePage: ...
    def count_issues(self, filters: IssueFilter) -> int: ...
    def list_details(self, issue_ids): ...
    def read_issue(self, key: str | int): ...
    def read_issue_record(self, key: int): ...
    def discussion(self, issue, rooms): ...
    def stored_comments(self, issue, offset: int, limit: int): ...
    def list_boards(self): ...
    def board_catalog(self): ...
    def board_version(self, board: str): ...
    def list_labels(self) -> list[str]: ...
    def create_board(self, viewer: IssueViewer, name: str): ...
    def rename_board(self, viewer: IssueViewer, board_id: str, name: str): ...
    def delete_board(self, viewer: IssueViewer, board_id: str) -> int: ...
    def open_issue(self, author: IssueAuthor, draft: IssueDraft, reader: IssueAttachmentReader): ...
    def update_issue(self, key: str, author: IssueAuthor | None, actor: IssueViewer, change: IssueChange,
                     reader: IssueAttachmentReader | None): ...
    def move_card(self, key: str, author: IssueAuthor | None, move: CardMove): ...
    def delete_issue(self, key: str, viewer: IssueViewer) -> None: ...
    def stage_attachments(self, knowledge_ids: list[str], file_ids: list[str],
                          reader: IssueAttachmentReader) -> tuple[list[str], list[str]]: ...
    def stage_activity(self, issue: IssueRecord, author: IssueAuthor, content: str,
                       activity: str | None = None) -> None: ...
    def bot_open_issue(self, agent: str, asker: str, draft: BotIssueDraft) -> BotIssueOpened: ...
    def bot_update_issue(self, agent: str, asker: str, number: int | str | None, change: BotIssueChange) -> BotIssueUpdated: ...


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


class AgentRecord(Protocol):
    owner_email: str | None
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
                 attachments: IssueAttachments, rooms: Rooms, bridges: IssueBridges):
        self.work = work
        self.issues = issues
        self.boards = boards
        self.signals = signals
        self.attachments = attachments
        self.rooms = rooms
        self.bridges = bridges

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

    def read_issue(self, key):
        issue = self._issue(key)
        return issue, self.issues.linked_rooms(issue)

    def discussion(self, issue, rooms):
        latest, comments = self.issues.discussion(issue, rooms)
        approvals = self.bridges.discussion_approvals(rooms)
        return latest, comments, approvals, self.issues.participants(issue, rooms)

    def stored_comments(self, issue, offset, limit):
        return self.issues.stored_comments(issue, offset, limit)

    def board_catalog(self):
        return self.boards.list()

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

    def stage_attachments(self, knowledge_ids, file_ids, reader):
        knowledge_ids, file_ids = list(dict.fromkeys(knowledge_ids)), list(dict.fromkeys(file_ids))
        if knowledge_ids:
            knowledge = self.attachments.knowledge(knowledge_ids, reader)
            if len(knowledge) != len(knowledge_ids) or any(not fact.active or not fact.readable for fact in knowledge):
                raise IssueRejected("missing", "Selected knowledge is unavailable")
        if file_ids:
            files = self.attachments.files(file_ids, reader)
            if len(files) != len(file_ids) or any(not fact.active or not fact.readable for fact in files):
                raise IssueRejected("missing", "Selected file is unavailable")
            for fact in files:
                if fact.file.visibility not in ("public", "workspace", "team"):
                    if not self.attachments.may_share_file(fact.file, reader):
                        raise IssueRejected("forbidden", "You cannot share this attachment with the issue")
                    self.attachments.make_public(fact.file)
        return knowledge_ids, file_ids

    def stage_activity(self, issue, author, content, activity=None):
        self.signals.activity(issue, author, content, activity)

    def open_issue(self, author, draft, reader):
        with self._transaction():
            assignee, name = self._assignee(draft.assignee)
            knowledge, files = self.stage_attachments(draft.knowledge_ids, draft.file_ids, reader)
            number = (self.issues.highest_number() or 0) + 1
            issue = self.issues.create(
                number, author, IssueDraft(draft.title, draft.description.strip(), self._board_id(draft.board), assignee,
                                           tuple(knowledge), tuple(files), draft.room),
                name, [{"source": assignee, "name": name}] if assignee else [],
            )
            if draft.room:
                self.issues.link_room(issue, draft.room)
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
                member = self.issues.agent(issue.assignee.split(":", 1)[1])
                if member is not None:
                    owner = f"human:{member.owner_email}"
            if not (actor.admin or author.source in (issue.created_by, issue.assignee) or
                    (owner is not None and author.source == owner)):
                raise IssueRejected("forbidden", "You do not have permission to reassign this issue")
            self._assign(issue, author, *self._assignee(change.assignee))
        if change.knowledge_ids is not None or change.file_ids is not None:
            knowledge, files = self.stage_attachments(change.knowledge_ids or [], change.file_ids or [], reader)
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
            if retired:
                self.bridges.expire_approvals(retired, now)
            self.bridges.dismiss_notifications(issue, retired)
            self.issues.delete(issue, retired, viewer.email)
            self._commit()


    def _bot_assignee(self, wanted, asker, alternative):
        email = asker.removeprefix("human:") if wanted.casefold() == "asker" and asker.startswith("human:") else wanted.removeprefix("human:")
        try:
            if "@" in email:
                return self._assignee(f"human:{email}")
        except IssueRejected:
            pass
        raise IssueRejected(
            "invalid",
            f'"{wanted}" is not a person of this team. Use "asker", a team member\'s email, or {alternative}.',
        )

    def _bot_board(self, name):
        return next((board for board in self.boards.list() if board.name.casefold() == name.casefold()), None)

    def _bot_board_creator(self, agent, author):
        member = self.issues.agent(agent)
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
