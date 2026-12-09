"""Memory implementations of the Issues and issue discussion ports."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from app.business.access import Principal
from app.business.conversations import Message
from app.business.issue_discussion import (
    FileView, IssueCopyCollision, IssueDiscussions, KnowledgeView, ParticipantFact, RequestRight,
)
from app.business.issues import ACTIVE_STATUSES, CARD_GAP, IssueAuthor, IssueLaneQuery, IssuePage, IssueRejected
from app.business.room_lifecycle import RoomLifecycleRejected
from tests.unit.shared_facts import MemoryAccess as SharedMemoryAccess
from tests.unit.shared_facts import MemoryAgents, MemoryMessages, room_value
from tests.unit.shared_facts import MemoryRooms as SharedMemoryRooms


ALICE = IssueAuthor("human:alice@example.net", "Alice")
BOT = IssueAuthor("openagents:agent-alpha", "Alpha")
READER = Principal("human", email="alice@example.net", workspace_id="workspace")
ROTATION = SimpleNamespace(agent_name="agent-alpha", status="active", owner_email="owner@example.net")
BETA = SimpleNamespace(agent_name="agent-beta", status="active", owner_email="beta-owner@example.net")


def room(name, *, service=None, status="active", is_channel=False, workspace_id="workspace", visibility="public"):
    return SimpleNamespace(id=name, name=name, title=name, status=status, service_id=service, visibility=visibility,
                           last_event_at=1, created_at=datetime.now(timezone.utc),
                           participants=[ROTATION], is_channel=is_channel, workspace_id=workspace_id)


class CatalogRooms(SharedMemoryRooms):
    """The shared Rooms over the issues' room catalog, as the issues' Workspace sees it."""

    def __init__(self, issues):
        super().__init__()
        self.issues = issues

    def room(self, name, *, lock=False):
        found = next((candidate for candidate in self.issues.room_catalog.values()
                      if candidate.name == name and candidate.workspace_id == self.issues.workspace_id), None)
        if found is None:
            return None
        return room_value(found.name, id=found.id, status=found.status,
                      visibility=getattr(found, "visibility", "public"))


def issue_agents(issues):
    """The shared Agents over the issues' agent records, so tests that add an agent there see it."""
    agents = MemoryAgents()
    agents.agents = issues.agents
    return agents


@dataclass
class Board:
    id: str
    name: str
    created_by: str


@dataclass
class Card:
    id: str
    number: int | None
    board_id: str | None
    status: str = "open"
    kanban_position: int | None = None
    created_by: str = "human:author@test"
    title: str = "Example"
    workspace_id: str = "workspace"
    description: str = ""
    created_by_name: str | None = None
    assignee: str | None = None
    assignee_name: str | None = None
    due_date: date | None = None
    labels: list = field(default_factory=list)
    participants: list = field(default_factory=list)
    knowledge_ids: list = field(default_factory=list)
    file_ids: list = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    closed_at: datetime | None = None


@dataclass
class File:
    id: str
    visibility: str


class MemoryBoards:
    def __init__(self, calls):
        self.boards = {}
        self.locked = []
        self.calls = calls
        self.next_id = 1

    def get(self, board_id, *, lock=False):
        if lock:
            self.calls.append(("board", board_id))
        return self.boards.get(board_id)

    def name_in_use(self, name, *, exclude=None):
        return any(board.name.lower() == name.lower() for board in self.boards.values() if board.id != exclude)

    def list(self):
        return list(self.boards.values())

    def keep_destination(self, board_id):
        board = self.boards.get(board_id)
        return board.name if board else None

    def new_id(self):
        board_id = str(self.next_id)
        self.next_id += 1
        return board_id

    def create(self, name, creator, *, board_id=None):
        row = Board(board_id or self.new_id(), name, creator)
        self.boards[row.id] = row
        return row

    def lock_order(self, board):
        self.locked.append(board)
        self.calls.append(("order", board))

    def rename(self, board, name):
        board.name = name

    def delete(self, board):
        del self.boards[board.id]


class MemoryIssues:
    def __init__(self, calls, work=None, *, workspace_id="workspace"):
        self.work = work
        self.workspace_id = workspace_id
        self.issues = {}
        self.saved = []
        self.records = []
        self.calls = calls
        self.room_links = defaultdict(list)
        self.room_catalog = {}
        self.agents = {agent.agent_name: agent for agent in (ROTATION, BETA)}
        self.members = {}
        self.saved_rosters = []
        self.comments = defaultdict(list)
        self.last_query = None

    @property
    def issue(self):
        return self.issues["issue"]

    def highest_number(self):
        return max((card.number for card in self.issues.values() if card.number is not None), default=None)

    def share_workspace_key(self):
        self.calls.append("workspace")

    def create(self, number, author, draft, assignee_name, participants):
        card = Card(str(uuid4()), number, draft.board, title=draft.title, created_by=author.source,
                    created_by_name=author.name, description=draft.description, assignee=draft.assignee,
                    assignee_name=assignee_name, participants=participants, knowledge_ids=list(draft.knowledge_ids),
                    file_ids=list(draft.file_ids))
        self.issues[card.id] = card
        return card

    def get(self, key, *, lock=False):
        if lock:
            self.calls.append(("issue", key))
        if isinstance(key, int) or key.isdecimal():
            return next((issue for issue in self.issues.values() if issue.number == int(key)), None)
        return self.issues.get(key)

    def _filtered(self, filters, board_id):
        return [
            card for card in self.issues.values()
            if (filters.board is None or card.board_id == board_id)
            and (not filters.unassigned or not card.assignee)
            and all((card.assignee or "").lower() == assignee for assignee in filters.assignees)
            and (card.status == filters.status if filters.status else not filters.active or card.status in ACTIVE_STATUSES)
            and (filters.text.lower() in card.title.lower() or filters.text.lower() in card.description.lower())
        ]

    @staticmethod
    def _rank(card):
        return card.kanban_position if card.kanban_position is not None else -(card.number or 0) * CARD_GAP

    def find(self, query, board_id):
        self.last_query = (query, board_id)
        cards = self._filtered(query.filters, board_id)
        offset, limit = query.offset, query.limit
        end = offset + limit
        if isinstance(query, IssueLaneQuery):
            lanes = defaultdict(list)
            for card in sorted(cards, key=lambda card: (card.status, self._rank(card), card.id)):
                lanes[card.status].append(card)
            page = [card for lane in lanes.values() for card in lane[offset:end]]
            next_cards = {status: lane[end].id for status, lane in lanes.items() if len(lane) > end}
            return IssuePage(page, end if next_cards else None, next_cards)
        if query.kanban:
            cards.sort(key=lambda card: (card.board_id is None, card.board_id or "", card.status, self._rank(card), card.id))
        else:
            cards.sort(key=lambda card: card.id, reverse=query.bot_order)
            cards.sort(key=lambda card: card.updated_at, reverse=True)
        return IssuePage(cards[offset:end], end if len(cards) > end else None, {})

    def count(self, filters, board_id):
        return len(self._filtered(filters, board_id))

    def list_details(self, issue_ids):
        counts = {key: sum(note.kind != "status" for note in self.comments[key]) for key in issue_ids}
        links = [(key, linked.name) for key in issue_ids for linked in self.linked_rooms(self.issues[key])]
        return counts, links

    def stored_comments(self, issue, offset, limit):
        comments = [note for note in self.comments[issue.id] if note.kind in ("comment", "result")]
        return comments[offset:offset + limit]

    def active_counts(self):
        return dict(Counter(card.board_id for card in self.issues.values() if card.status in ACTIVE_STATUSES))

    def board_version(self, board_id):
        cards = [card for card in self.issues.values() if card.board_id == board_id]
        return len(cards), max((card.updated_at for card in cards), default=None)

    def labels(self):
        return [card.labels for card in self.issues.values()]

    def board_cards(self, board_id):
        self.calls.append(("cards", board_id))
        return [card for card in self.issues.values() if card.board_id == board_id]

    def lane_ranks(self, issue, status):
        return sorted(
            ((card.id, self._rank(card)) for card in self.issues.values()
             if card.board_id == issue.board_id and card.id != issue.id and card.status == status),
            key=lambda pair: (pair[1], pair[0]),
        )

    def spread_lane(self, issue, status, positions):
        for id_, rank in positions:
            self.issues[id_].kanban_position = rank

    def append_comment(self, issue, author, text, kind):
        self.records.append((issue.id, author.source, text, kind))
        self.add_comment(issue, author, text, kind, [], None)

    def add_comment(self, issue, author, text, kind, file_ids, source_event_id):
        note = SimpleNamespace(id=str(uuid4()), author=author.source, author_name=author.name,
                               content=text, kind=kind, file_ids=file_ids, source_event_id=source_event_id,
                               created_at=datetime.now(timezone.utc))
        self.comments[issue.id].insert(0, note)
        return note

    def save(self, issue):
        self.saved.append(issue.id)
        self.saved_rosters.append(issue.participants[:])
        if self.work:
            self.work.stage(f"status: {issue.status}")

    def linked_rooms(self, issue):
        return [linked for linked in self.room_links[issue.id]
                if linked.workspace_id == issue.workspace_id and linked.status != "deleted"]

    def room_is_shared(self, issue, room):
        return any(key != issue.id and any(linked.id == room.id for linked in rooms)
                   for key, rooms in self.room_links.items())

    def participant(self, email):
        return self.members.get(email.lower())

    def agent_author(self, agent):
        if agent == ROTATION.agent_name:
            return BOT
        return IssueAuthor(f"openagents:{agent}", getattr(self.agents.get(agent), "display_name", None) or agent)

    def link_room(self, issue, room_id, *, bot=False):
        channel = next(
            (candidate for candidate in self.room_catalog.values()
             if candidate.workspace_id == self.workspace_id and (candidate.name if bot else candidate.id) == room_id),
            None,
        )
        if channel is None:
            return
        linked = self.room_links[issue.id]
        if all(existing.id != channel.id for existing in linked):
            linked.append(channel)
            if self.work:
                self.work.stage("issue link")

    def touch(self, issue):
        if self.work:
            self.work.stage("activity time")

    def delete(self, issue, retired_rooms, email):
        self.calls.append(("delete", issue.id, [room.name for room in retired_rooms], email))
        del self.issues[issue.id]


class MemorySignals:
    def __init__(self, work=None):
        self.signals = []
        self.activities = []
        self.work = work

    def mentioned(self, issue, author):
        self.signals.append((issue.id, author.source))

    def status_changed(self, issue, author, status):
        self.signals.append((issue.id, issue.status, status))

    def assigned(self, issue, author):
        self.signals.append((issue.id, issue.assignee, author.source))

    def activity(self, issue, author, content, activity=None):
        self.activities.append((issue.id, author, content, activity))
        self.work.stage("activity")

    def participants_added(self, issue, author, recipients):
        self.work.stage(("participants added", recipients))

    def result_shared(self, *_):
        self.work.stage("result shared")


class MemoryAttachments:
    def __init__(self):
        self.entries = {}
        self.records = {}
        self.shareable = set()
        self.checked = []
        self.promoted = []

    def knowledge(self, ids, reader):
        self.checked.append(("knowledge", reader))
        return [self.entries[id_] for id_ in ids if id_ in self.entries]

    def files(self, ids, reader):
        self.checked.append(("files", reader))
        return [self.records[id_] for id_ in ids if id_ in self.records]

    def may_share_file(self, file, reader):
        self.checked.append(("share", reader))
        return file.id in self.shareable

    def make_public(self, file):
        self.promoted.append(file.id)
        file.visibility = "public"


@dataclass
class Room:
    name: str
    status: str = "active"
    workspace_id: str = "workspace"

    @property
    def id(self):
        return self.name


class MemoryRooms:
    def __init__(self, calls):
        self.calls = calls
        self.by_name = {}

    def room(self, name):
        return self.by_name.get(name)

    def retire(self, room):
        self.calls.append(("retire", room.name))
        room.status = "deleted"


class MemoryBridges:
    def __init__(self, calls):
        self.calls = calls
        self.approval_rows = {}

    def cancel_workflow(self, room):
        self.calls.append(("cancel", room.name))

    def expire_room_approvals(self, workspace, rooms, when):
        assert workspace == "workspace"
        self.calls.append(("expire", rooms))

    def dismiss_issue(self, workspace, issue, rooms):
        assert workspace == "workspace"
        self.calls.append(("dismiss", issue, rooms))

    def discussion_approvals(self, workspace, rooms):
        assert workspace == "workspace"
        return [row for name in rooms for row in self.approval_rows.get(name, ())]

    def discussion_receipt(self, approval):
        return approval


class MemoryWork:
    def __init__(self):
        self.pending = []
        self.commits = []
        self.rollbacks = []
        self.written = False
        self.copy_collision = False
        self.opened = 0

    @property
    def committed(self):
        return len(self.commits)

    @property
    def rolled_back(self):
        return len(self.rollbacks)

    def open(self):
        assert not self.pending
        self.opened += 1
        self.written = False

    def write(self):
        self.written = True

    def stage(self, value):
        self.pending.append(value)

    def commit(self):
        assert self.written, "The operation did not mark the transaction for commit"
        self.commits.append(self.pending[:])
        self.pending.clear()

    def rollback(self):
        self.rollbacks.append(self.pending[:])
        self.pending.clear()

    def commit_copy(self):
        if self.copy_collision:
            raise IssueCopyCollision()
        self.commit()


class MemoryDiscussion:
    def __init__(self, work, issues):
        self.work = work
        self.issues = issues
        self.sharing_reads = []
        self.sharing_modes = {ROTATION.owner_email: "approval"}
        self.copies = {}
        self.copy_lookups = []
        self.appended = []
        self.files = {}
        self.knowledge = {}

    def authors(self, issue):
        return []

    def active_agents(self):
        return list(self.issues.agents.values())

    def copied(self, issue_id, event_id):
        self.copy_lookups.append((issue_id, event_id))
        return self.copies.get((issue_id, event_id))

    def append(self, issue, author, text, file_ids, source_event_id):
        self.work.stage("comment")
        self.appended.append((author, text, file_ids, source_event_id))
        return self.issues.add_comment(issue, author, text, "result" if source_event_id else "comment", file_ids, source_event_id)

    def comment_receipt(self, comment):
        return {**vars(comment), "created_at": comment.created_at.isoformat()}

    def latest(self, rooms):
        return {room.name: {"content": room.name} for room in rooms}

    def discussion(self, issue, rooms, limit=None):
        comments = [self.comment_receipt(note) for note in reversed(self.issues.comments[issue.id])
                    if not limit or note.kind in ("comment", "result")]
        comments.extend({
            "id": f"reply-{linked.id}", "content": linked.name, "file_ids": ["visible", "hidden"],
            "author": BOT.source, "author_name": BOT.name, "kind": "result", "source_event_id": f"reply-{linked.id}",
            "created_at": linked.created_at.isoformat(),
        } for linked in rooms if not linked.is_channel)
        return comments[-limit:] if limit else comments

    def sharing(self, issue, email):
        self.sharing_reads.append((issue.id, email))
        return self.sharing_modes.get(email, "no")

    def save_sharing(self, issue, email, mode):
        self.work.stage(("sharing", issue.id, email, mode))

    def issue_by_id(self, key):
        return self.issues.get(key)

    def ordered_files(self, ids):
        return [self.files[id_] for id_ in ids if id_ in self.files]

    def knowledge_references(self, ids):
        return [self.knowledge[id_] for id_ in ids if id_ in self.knowledge]


class MemoryAccess:
    def __init__(self, work, allowed):
        self.work = work
        self.allowed = allowed
        self.commits_before_request_check = []
        self.readable_files = {"visible": FileView("visible", "visible.txt", "text/plain", 5)}
        self.participants = {
            ("human", ALICE.source.removeprefix("human:")): ParticipantFact(ALICE.name),
            ("agent", "yumi"): ParticipantFact("Yumi", personal_assistant=True),
        }

    def participant(self, kind, key):
        return self.participants.get((kind, key))

    def can_request(self, agent, email):
        self.commits_before_request_check.append(len(self.work.commits))
        return RequestRight(False, self.allowed)

    def owner_name(self, email):
        return "Beta owner" if email == BETA.owner_email else "The agent owner"

    def file_facts(self, ids, reader):
        return [(self.readable_files.get(id_) or FileView(id_, f"{id_}.txt", "text/plain", 5),
                 id_ in self.readable_files) for id_ in ids]

    def knowledge_facts(self, ids, reader):
        return [(KnowledgeView(id_, id_, id_), id_ == "allowed") for id_ in ids]


class MemoryWorkRooms:
    def __init__(self, work, issues, failure, event_writes):
        self.work = work
        self.issues = issues
        self.failure = failure
        self.event_writes = iter(event_writes)
        self.commits_before_authorization = []
        self.posts = []

    def workspace_id(self):
        return "workspace"

    def event_write_allowed(self):
        self.commits_before_authorization.append(len(self.work.commits))
        return next(self.event_writes)

    def stage_room(self, request):
        if self.failure == "room":
            raise RoomLifecycleRejected("reserved_channel_forbidden")
        self.work.stage("room creation")
        name = "issue-work-new"
        self.issues.room_catalog[name] = room(name, workspace_id=self.issues.workspace_id)
        return name

    def stage_post(self, room, request, text, files):
        self.work.stage("kickoff")
        if self.failure:
            raise IssueRejected("invalid", "Could not save kickoff")
        self.posts.append((room, request, text, files))
        return Message("msg", "workspace", "workspace.message.posted", request.author.source,
                       f"channel/{room}", 23, {"content": text}, {}, "network")


def issue_service(*, allowed=True, failure=False, event_writes=(True, True), issues=None):
    if issues is None:
        issues = MemoryIssues([], MemoryWork())
        issues.issues["issue"] = Card("issue", 12, None, created_by=ALICE.source, created_by_name=ALICE.name,
                                     title="Review", description="Check the evidence",
                                     participants=[{"source": BOT.source, "name": BOT.name}])
    work = issues.work
    messages = MemoryMessages()
    messages.messages["event"] = SimpleNamespace(
        id="event", network_id="workspace", target="channel/existing-work",
        type="workspace.message.posted", source=BOT.source, payload={"content": "Found it"},
    )
    operation = IssueDiscussions(work, issues, MemoryDiscussion(work, issues), MemoryAccess(work, allowed),
                                 None, MemorySignals(work), MemoryBridges(issues.calls),
                                 MemoryWorkRooms(work, issues, failure, event_writes),
                                 CatalogRooms(issues), issue_agents(issues), messages, SharedMemoryAccess())
    return operation, work, issues
