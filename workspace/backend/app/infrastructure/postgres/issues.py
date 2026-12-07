"""PostgreSQL issue and board ports for the request's shared transaction."""

import logging
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import BigInteger, bindparam, cast, func, or_, select, update

from app.business.issues import (
    ACTIVE_STATUSES, CARD_GAP, IssueAuthor, IssueFileFact, IssueKnowledgeFact, IssueLaneQuery, IssuePage,
)
from app.business.files import reader_of
from app.infrastructure.issue_discussion import link_issue_room, linked_issue_rooms
from app.infrastructure.issue_signals import (
    append_issue_comment, issue_followers, issue_signal_channel, issue_snippet,
    notify_issue_activity, signal_issue_people,
)
from app.infrastructure.postgres.conversations import _scope_state
from app.models import (
    ApprovalRequest, Channel, FileRecord, Issue, IssueBoard, IssueComment, IssueThread, KnowledgeEntry, NotificationRecord,
    User, WorkflowRun, Workspace, WorkspaceMember, WorkspaceMembership,
)
from app.services.access_model import Principal, can_manage, can_read_knowledge, resource_for_file

logger = logging.getLogger("app.routers.issues")


def _db():
    store = _scope_state.get().store
    return store.db, store.workspace_id


def card_position():
    return func.coalesce(Issue.kanban_position, -cast(func.coalesce(Issue.number, 0), BigInteger) * CARD_GAP)


class PostgresIssueBoards:
    def get(self, board_id, *, lock=False):
        db, workspace = _db()
        query = select(IssueBoard).where(IssueBoard.workspace_id == workspace, IssueBoard.id == board_id)
        return db.execute(query.with_for_update() if lock else query).scalar_one_or_none()

    def list(self):
        db, workspace = _db()
        return list(db.scalars(select(IssueBoard).where(IssueBoard.workspace_id == workspace)
                               .order_by(IssueBoard.created_at, IssueBoard.id)))

    def name_in_use(self, name, *, exclude=None):
        db, workspace = _db()
        query = select(IssueBoard.id).where(IssueBoard.workspace_id == workspace, func.lower(IssueBoard.name) == name.lower())
        if exclude:
            query = query.where(IssueBoard.id != exclude)
        return db.scalar(query.limit(1)) is not None

    def lock_order(self, board):
        db, workspace = _db()
        if db.get_bind().dialect.name == "postgresql":
            # A board move must not take a key lock that blocks notification inserts.
            db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"issue-kanban/{workspace}/{board}", 0))))

    def keep_destination(self, board_id):
        db, workspace = _db()
        return db.scalar(select(IssueBoard.name).where(IssueBoard.workspace_id == workspace, IssueBoard.id == board_id)
                         .with_for_update(read=True, key_share=True))

    def new_id(self):
        return str(uuid.uuid4())

    def create(self, name, creator, *, board_id=None):
        db, workspace = _db()
        board = IssueBoard(id=board_id, workspace_id=workspace, name=name, created_by=creator)
        db.add(board)
        db.flush()
        return board

    def rename(self, board, name):
        board.name = name

    def delete(self, board):
        db, _ = _db()
        db.delete(board)


class PostgresIssues:
    def get(self, key, *, lock=False):
        db, workspace = _db()
        match = (Issue.number == int(key) if isinstance(key, int) or re.fullmatch(r"[0-9]{1,9}", key)
                 else Issue.id == key)
        query = select(Issue).where(Issue.workspace_id == workspace, match)
        return db.execute(query.with_for_update() if lock else query).scalar_one_or_none()

    def share_workspace_key(self):
        db, workspace = _db()
        if db.get_bind().dialect.name == "postgresql":
            db.execute(select(Workspace.id).where(Workspace.id == workspace).with_for_update(read=True, key_share=True))

    def highest_number(self):
        db, workspace = _db()
        db.execute(select(Workspace.id).where(Workspace.id == workspace).with_for_update())
        return db.scalar(select(func.max(Issue.number)).where(Issue.workspace_id == workspace))

    def create(self, number, author, draft, assignee_name, participants):
        db, workspace = _db()
        issue = Issue(
            number=number, workspace_id=workspace, title=draft.title, description=draft.description,
            board_id=draft.board, assignee=draft.assignee, assignee_name=assignee_name,
            knowledge_ids=list(draft.knowledge_ids), file_ids=list(draft.file_ids), participants=participants,
            created_by=author.source, created_by_name=author.name,
        )
        db.add(issue)
        db.flush()
        return issue

    def _search(self, workspace, filters, board_id):
        query = select(Issue).where(Issue.workspace_id == workspace)
        if filters.board is not None:
            query = query.where(Issue.board_id == board_id)
        if filters.unassigned:
            query = query.where(or_(Issue.assignee.is_(None), Issue.assignee == ""))
        for assignee in filters.assignees:
            query = query.where(func.lower(Issue.assignee) == assignee)
        if filters.status:
            query = query.where(Issue.status == filters.status)
        elif filters.active:
            query = query.where(Issue.status.in_(ACTIVE_STATUSES))
        if filters.text:
            query = query.where(Issue.title.icontains(filters.text, autoescape=True) |
                                Issue.description.icontains(filters.text, autoescape=True))
        return query

    def count(self, filters, board_id):
        db, workspace = _db()
        return db.scalar(select(func.count()).select_from(self._search(workspace, filters, board_id).subquery())) or 0

    def find(self, query, board_id):
        db, workspace = _db()
        filtered = self._search(workspace, query.filters, board_id)
        offset, limit = query.offset, query.limit
        if isinstance(query, IssueLaneQuery):
            ranked = filtered.with_only_columns(Issue.id, func.row_number().over(
                partition_by=Issue.status, order_by=(card_position(), Issue.id),
            ).label("n")).subquery()
            page = db.execute(select(Issue, ranked.c.n).join(ranked, ranked.c.id == Issue.id)
                              .where(ranked.c.n.between(offset + 1, offset + limit + 1))
                              .order_by(Issue.status, ranked.c.n))
            rows, next_cards = [], {}
            for card, n in page:
                if n > offset + limit:
                    next_cards[card.status] = card.id
                else:
                    rows.append(card)
            return IssuePage(rows, offset + limit if next_cards else None, next_cards)
        if query.kanban:
            order = (Issue.board_id, Issue.status, card_position(), Issue.id)
        else:
            order = (Issue.updated_at.desc(), Issue.id.desc() if query.bot_order else Issue.id)
        rows = list(db.scalars(filtered.order_by(*order).offset(offset).limit(limit + 1)))
        return IssuePage(rows[:limit], offset + limit if len(rows) > limit else None, {})

    def list_details(self, issue_ids):
        db, workspace = _db()
        counts = dict(db.execute(select(IssueComment.issue_id, func.count())
                                 .where(IssueComment.issue_id.in_(issue_ids), IssueComment.kind != "status")
                                 .group_by(IssueComment.issue_id)).all())
        links = db.execute(select(IssueThread.issue_id, Channel.name).join(Channel, Channel.id == IssueThread.channel_id)
                           .where(IssueThread.issue_id.in_(issue_ids), Channel.workspace_id == workspace,
                                  Channel.status != "deleted")).all()
        return counts, links

    def linked_rooms(self, issue):
        db, _ = _db()
        return linked_issue_rooms(db, issue)

    def stored_comments(self, issue, offset, limit):
        db, _ = _db()
        return list(db.scalars(select(IssueComment).where(
            IssueComment.issue_id == issue.id, IssueComment.kind.in_(("comment", "result")),
        ).order_by(IssueComment.created_at.desc(), IssueComment.id.desc()).offset(offset).limit(limit)))

    def active_counts(self):
        db, workspace = _db()
        return dict(db.execute(select(Issue.board_id, func.count()).where(
            Issue.workspace_id == workspace, Issue.status.in_(ACTIVE_STATUSES),
        ).group_by(Issue.board_id)).all())

    def board_version(self, board_id):
        db, workspace = _db()
        return db.execute(select(func.count(), func.max(Issue.updated_at)).where(
            Issue.workspace_id == workspace, Issue.board_id == board_id,
        )).one()

    def labels(self):
        db, workspace = _db()
        return list(db.scalars(select(Issue.labels).where(Issue.workspace_id == workspace)))

    def board_cards(self, board_id):
        db, workspace = _db()
        return list(db.scalars(select(Issue).where(Issue.workspace_id == workspace, Issue.board_id == board_id)
                               .order_by(Issue.id).with_for_update()))

    def lane_ranks(self, issue, status):
        db, workspace = _db()
        rank = card_position()
        return db.execute(select(Issue.id, rank).where(
            Issue.workspace_id == workspace, Issue.board_id == issue.board_id, Issue.status == status,
            Issue.id != issue.id,
        ).order_by(rank, Issue.id)).all()

    def spread_lane(self, issue, status, positions):
        db, workspace = _db()
        table = Issue.__table__
        db.connection().execute(update(table).where(
            table.c.id == bindparam("card_id"), table.c.workspace_id == workspace,
            table.c.board_id == issue.board_id, table.c.status == status,
        ).values(kanban_position=bindparam("rank"), updated_at=table.c.updated_at),
            [{"card_id": key, "rank": rank} for key, rank in positions],
        )

    def participant(self, email):
        db, workspace = _db()
        return db.execute(select(User).join(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace, func.lower(User.email) == email.lower(),
        )).scalar_one_or_none()

    def agent(self, name):
        db, workspace = _db()
        return db.get(WorkspaceMember, (workspace, name))

    def agent_author(self, agent):
        member = self.agent(agent)
        return IssueAuthor(f"openagents:{agent}", member.display_name if member and member.display_name else agent)

    def link_room(self, issue, room, *, bot=False):
        db, workspace = _db()
        if bot:
            channel = db.execute(select(Channel).where(Channel.workspace_id == workspace, Channel.name == room)).scalar_one_or_none()
        else:
            channel = db.get(Channel, room)
        if channel is not None:
            link_issue_room(db, issue, channel)

    def append_comment(self, issue, author, text, kind):
        db, _ = _db()
        append_issue_comment(db, issue, author.source, text, kind, author_name=author.name)

    def save(self, issue):
        db, _ = _db()
        db.add(issue)

    def touch(self, issue):
        issue.updated_at = datetime.now(timezone.utc)

    def room_is_shared(self, issue, room):
        db, _ = _db()
        return db.scalar(select(IssueThread.issue_id).where(
            IssueThread.channel_id == room.id, IssueThread.issue_id != issue.id,
        ).limit(1)) is not None

    def delete(self, issue, retired_rooms, email):
        db, workspace = _db()
        logger.info("issue deleted ws=%s id=%s title=%r by=%s retired=%s",
                    workspace, issue.id, issue.title, email, [room.name for room in retired_rooms])
        db.delete(issue)


def _reader_principal(reader, workspace):
    return Principal(reader.kind, reader.email, reader.role, reader.agent_name, reader.owner_email, workspace)


class PostgresIssueAttachments:
    def __init__(self, file_access):
        self.file_access = file_access

    def _facts(self, model, ids, can_read):
        db, workspace = _db()
        rows = db.scalars(select(model).where(model.workspace_id == workspace, model.id.in_(ids))).all()
        # The previous check skipped access reads when any selection was unavailable
        # and stopped reading after the first refusal.
        check_readability = len(rows) == len(ids) and all(row.status == "active" for row in rows)
        for row in rows:
            readable = can_read(row) if check_readability else None
            yield row, row.status == "active", readable
            if readable is False:
                check_readability = False

    def knowledge(self, ids, reader):
        db, workspace = _db()
        principal = _reader_principal(reader, workspace)
        return [IssueKnowledgeFact(row.id, active, readable)
                for row, active, readable in self._facts(
                    KnowledgeEntry, ids, lambda row: can_read_knowledge(db, workspace, principal, row))]

    def files(self, ids, reader):
        # Files answers who reads a file, with one held reader for the whole selection.
        held = self.file_access.hold(reader_of(reader.kind, email=reader.email, role=reader.role,
                                               agent_name=reader.agent_name, owner_email=reader.owner_email))
        return [IssueFileFact(row, active, readable)
                for row, active, readable in self._facts(
                    FileRecord, ids, lambda row: self.file_access.readable(held, row))]

    def may_share_file(self, file, reader):
        db, workspace = _db()
        return can_manage(db, _reader_principal(reader, workspace), resource_for_file(file), workspace)

    def make_public(self, file):
        file.visibility = "public"


class PostgresIssueBridges:
    def discussion_approvals(self, rooms):
        db, workspace = _db()
        names = {room.name for room in rooms}
        return list(db.scalars(select(ApprovalRequest).where(
            ApprovalRequest.workspace_id == workspace, ApprovalRequest.channel_name.in_(names),
            ApprovalRequest.kind == "issue_agent_request",
        )))

    def cancel_workflow(self, room):
        db, workspace = _db()
        # Shares the cancellation rule with Workflow until its port replaces this bridge.
        runs = db.execute(select(WorkflowRun).where(
            WorkflowRun.workspace_id == workspace,
            WorkflowRun.channel_name == room.name,
            WorkflowRun.status.in_(["running", "paused"]),
        )).scalars().all()
        for run in runs:
            run.status = "cancelled"
        db.flush()

    def expire_approvals(self, rooms, when):
        db, workspace = _db()
        names = [room.name for room in rooms]
        for approval in db.scalars(select(ApprovalRequest).where(
            ApprovalRequest.workspace_id == workspace, ApprovalRequest.channel_name.in_(names),
            ApprovalRequest.status == "pending",
        )):
            approval.status, approval.resolved_by, approval.resolved_at = "expired", "system", when

    def dismiss_notifications(self, issue, rooms):
        db, workspace = _db()
        retired = [room.name for room in rooms]
        for notification in db.scalars(select(NotificationRecord).where(
            NotificationRecord.workspace_id == workspace, NotificationRecord.status == "active",
            or_(NotificationRecord.channel_name.in_([issue_signal_channel(issue.id), *retired]),
                (NotificationRecord.kind == "issue_completed") &
                NotificationRecord.action_ref.endswith(f":{issue.id}")),
        )):
            notification.status = "dismissed"


class PostgresIssueSignals:
    def result_shared(self, issue, sharer, result_author, content):
        db, workspace = _db()
        signal_issue_people(db, db.get(Workspace, workspace), issue, sharer.source, issue_followers(issue), "issue",
                            f"{result_author.name} shared a result in {issue.title}", issue_snippet(content))

    def participants_added(self, issue, author, recipients):
        db, workspace = _db()
        signal_issue_people(db, db.get(Workspace, workspace), issue, author.source, recipients, "issue",
                            f"{author.name} added you to {issue.title}", issue_snippet(issue.description))

    def status_changed(self, issue, author, status):
        db, workspace = _db()
        signal_issue_people(db, db.get(Workspace, workspace), issue, author.source, issue_followers(issue),
                            "issue", f"{author.name} updated {issue.title}", f"{issue.status} → {status}")

    def assigned(self, issue, author):
        db, workspace = _db()
        signal_issue_people(db, db.get(Workspace, workspace), issue, author.source,
                            {issue.assignee.removeprefix("human:")}, "issue",
                            f"{author.name} assigned you {issue.title}", issue_snippet(issue.description))

    def mentioned(self, issue, author):
        self.activity(issue, author, issue.description)

    def activity(self, issue, author, content, activity=None):
        db, workspace = _db()
        notify_issue_activity(db, db.get(Workspace, workspace), issue, author.source, author.name, content, activity)
