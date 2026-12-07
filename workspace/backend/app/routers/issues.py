"""Shared issues: human discussion is independent of agent execution.

Only human comments mentioning an agent already on the issue start work.
Adding participants, ordinary discussion, and linking existing work stay passive.
"""

import uuid
import re
import logging
from datetime import date, datetime, timezone
from typing import Literal, Optional

from fastapi import BackgroundTasks, APIRouter, Depends, Header, HTTPException, Query
from pydantic_core import PydanticCustomError
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.access import resolve_current_user, verify_workspace_access
from app.database import get_db
from app.boundary.issues import (
    http_issues, issue_attachment_reader, issue_viewer, legacy_issue_discussion, legacy_issue_signals,
)
from app.business.issues import (
    TEAM_BOARD, TEAM_NAME, CardMove, IssueAuthor, IssueChange, IssueDraft, IssueFilter,
    IssueLaneQuery, IssueListQuery, IssueViewer, may_delete_issue, may_manage_board, normalized_board_name,
)
from app.models import Channel, Issue, IssueComment, IssueAgentSharing, WorkspaceMember, WorkspaceMembership, User
from app.response import success_response
from app.services.message_staging import try_stage_message_blocking
from app.boundary.room_lifecycle import stage_trusted_room
from app.routers.network import _resolve_workspace
from app.services.event_store import EventStore, ReceiptId, Service
from openagents.core.onm_events import Event

router = APIRouter(prefix="/v1/issues", tags=["Issues"])
IssueStatus = Literal["open", "in_progress", "paused", "verifying", "closed"]



class ActorRequest(BaseModel):
    source: str = Field(default="human:user", max_length=320)
    source_name: Optional[str] = Field(default=None, max_length=240)


class CreateIssueRequest(ActorRequest):
    assignee: Optional[str] = Field(default=None, max_length=330)
    knowledge_ids: list[str] = Field(default_factory=list, max_length=100)
    file_ids: list[str] = Field(default_factory=list, max_length=100)
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(default="", max_length=50000)
    channel_name: Optional[str] = None
    board_id: Optional[str] = Field(default=None, max_length=64)

    @field_validator("title", mode="before")
    @classmethod
    def title_not_blank(cls, value):
        return value.strip() if isinstance(value, str) else value


class UpdateIssueRequest(ActorRequest):
    due_date: Optional[date] = None

    @field_validator("due_date", mode="before")
    @classmethod
    def calendar_date_only(cls, value):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)):
            raise PydanticCustomError("due_date_format", "Due date must be YYYY-MM-DD or null")
        return value

    knowledge_ids: Optional[list[str]] = Field(default=None, max_length=100)
    file_ids: Optional[list[str]] = Field(default=None, max_length=100)
    title: Optional[str] = Field(default=None, min_length=1, max_length=240)
    description: Optional[str] = Field(default=None, max_length=50000)
    status: Optional[IssueStatus] = None
    assignee: Optional[str] = Field(default=None, max_length=330)
    labels: Optional[list[str]] = Field(default=None, max_length=20)
    board_id: Optional[str] = Field(default=None, max_length=64)

    @field_validator("labels")
    @classmethod
    def clean_labels(cls, values):
        if values is None:
            return values
        result = []
        for value in values:
            value = value.strip()
            if not value or len(value) > 40:
                raise PydanticCustomError("label_length", "Labels must be between 1 and 40 characters")
            if value.casefold() not in {item.casefold() for item in result}:
                result.append(value)
        return result

    @field_validator("title", mode="before")
    @classmethod
    def title_not_blank(cls, value):
        return value.strip() if isinstance(value, str) else value


class CommentRequest(ActorRequest):
    knowledge_ids: list[str] = Field(default_factory=list, max_length=100)
    file_ids: list[str] = Field(default_factory=list, max_length=20)
    content: str = Field(default="", max_length=50000)
    source_event_id: Optional[str] = None
    reply_to_event_id: Optional[str] = None


class MoveCardRequest(ActorRequest):
    board: str = Field(min_length=1, max_length=64)
    status: IssueStatus
    before: Optional[str] = Field(default=None, max_length=64)


class LinkThreadRequest(ActorRequest):
    channel_name: str


class BoardRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)

    @field_validator("name", mode="before")
    @classmethod
    def name_not_blank(cls, value):
        return normalized_board_name(value) if isinstance(value, str) else value


class ParticipantRequest(BaseModel):
    kind: Literal["human", "agent"]
    id: str = Field(min_length=1, max_length=320)


class AddParticipantsRequest(BaseModel):
    participants: list[ParticipantRequest] = Field(min_length=1, max_length=100)


def _access(network, db, token, authorization, write=False):
    workspace = _resolve_workspace(db, network)
    if not workspace:
        raise HTTPException(404, "Workspace not found")
    if not verify_workspace_access(
        workspace, token, authorization, db, min_role="member" if write else None
    ):
        raise HTTPException(
            403, "You do not have access to this action in this workspace"
        )
    return workspace


def _issue(db, workspace, issue_id, lock=False):
    # Links use the per-workspace number (/issues/42); the id works everywhere.
    match = (
        Issue.number == int(issue_id)
        if re.fullmatch(r"[0-9]{1,9}", issue_id)
        else Issue.id == issue_id
    )
    query = select(Issue).where(Issue.workspace_id == workspace.id, match)
    if lock:
        query = query.with_for_update()
    issue = db.execute(query).scalar_one_or_none()
    if not issue:
        raise HTTPException(404, "Issue not found")
    return issue


def _issue_author(db, authorization, source, source_name=None):
    # A verified human identity wins over client-provided attribution. Machine
    # tokens remain trusted, as elsewhere in the workspace API.
    user = resolve_current_user(db, authorization)
    if user:
        return IssueAuthor(f"human:{user.email}", getattr(user, "display_name", None) or user.email)
    if (
        not source.startswith(("human:", "openagents:"))
        or not source.split(":", 1)[1].strip()
    ):
        return None
    return IssueAuthor(source, (source_name or "").strip() or source.split(":", 1)[1])


def _actor(db, authorization, source, source_name=None):
    author = _issue_author(db, authorization, source, source_name)
    if author is None:
        raise HTTPException(422, "Source must identify a human or agent")
    return author.source, author.name


def _validate_context(db, workspace, viewer, knowledge_ids, file_ids):
    with http_issues(db, workspace.id) as operations:
        return operations.stage_attachments(knowledge_ids, file_ids, issue_attachment_reader(viewer))


def _comment(comment):
    return legacy_issue_discussion().comment_data(comment)


def _iso(value):
    return legacy_issue_discussion().issue_time(value)


def _linked_channels(db, issue):
    return legacy_issue_discussion().linked_issue_rooms(db, issue)


def _participants(db, issue, channels):
    return legacy_issue_discussion().issue_participants(db, issue, channels)


def _add_comment(db, issue, author, content, kind="comment", source_event_id=None, author_name=None):
    return legacy_issue_signals().append_issue_comment(db, issue, author, content, kind, source_event_id, author_name)


def _notify_issue_activity(db, workspace, issue, actor, actor_name, content, activity=None):
    with http_issues(db, workspace.id) as operations:
        operations.stage_activity(issue, IssueAuthor(actor, actor_name), content, activity)


def _context_metadata(db, workspace, viewer, issue):
    from app.models import KnowledgeEntry, FileRecord
    from app.services.access_model import can_read_knowledge, can_read_file
    files = db.execute(select(FileRecord).where(FileRecord.workspace_id == workspace.id, FileRecord.id.in_(issue.file_ids or []), FileRecord.status == "active")).scalars().all()
    knowledge = db.execute(select(KnowledgeEntry).where(KnowledgeEntry.workspace_id == workspace.id, KnowledgeEntry.id.in_(issue.knowledge_ids or []), KnowledgeEntry.status == "active")).scalars().all()
    return {
        "attachments": [{"file_id": f.id, "filename": f.filename, "content_type": f.content_type, "size": f.size} for f in files if can_read_file(db, str(workspace.id), viewer, f)],
        "knowledge": [{"id": k.id, "title": k.title} for k in knowledge if can_read_knowledge(db, str(workspace.id), viewer, k)],
    }


def _serialize(issue):
    return {
        key: getattr(issue, key)
        for key in (
            "id",
            "number",
            "title",
            "description",
            "status",
            "assignee",
            "assignee_name",
            "labels",
            "knowledge_ids",
            "file_ids",
            "created_by",
            "created_by_name",
            "participants",
        )
    } | {
        "board_id": issue.board_id or TEAM_BOARD,
        "due_date": issue.due_date.isoformat() if issue.due_date else None,
        "created_at": _iso(issue.created_at),
        "updated_at": _iso(issue.updated_at),
    }


def _attach_comment_files(db, workspace, viewer, discussion):
    from app.models import FileRecord
    from app.services.access_model import can_read_file
    ids = {i for item in discussion for i in item.get("file_ids") or []}
    if not ids:
        return
    files = {f.id: f for f in db.execute(select(FileRecord).where(
        FileRecord.workspace_id == workspace.id, FileRecord.id.in_(ids), FileRecord.status == "active",
    )).scalars() if can_read_file(db, str(workspace.id), viewer, f)}
    for item in discussion:
        item["attachments"] = [
            {"file_id": f.id, "filename": f.filename, "content_type": f.content_type, "size": f.size}
            for f in (files.get(i) for i in item.get("file_ids") or []) if f
        ]


def _channel(db, workspace, name):
    channel = db.execute(
        select(Channel).where(
            Channel.workspace_id == workspace.id,
            Channel.name == name,
            Channel.status != "deleted",
        )
    ).scalar_one_or_none()
    if not channel:
        raise HTTPException(404, "Thread not found")
    return channel


def _viewer(db, workspace, token, authorization):
    # Permission model: issues are workspace-wide, but the threads linked to
    # them keep their own visibility. A private thread never shows through an
    # issue to someone who is not inside it.
    from app.services.visibility import resolve_viewer
    return resolve_viewer(db, workspace, token, authorization)


def _can_see(db, workspace, viewer, channel_name):
    from app.services.visibility import can_view_channel_name
    return can_view_channel_name(db, workspace.id, viewer, channel_name)


def _visible_channel(db, workspace, viewer, name):
    channel = _channel(db, workspace, name)
    if not _can_see(db, workspace, viewer, channel.name):
        raise HTTPException(404, "Thread not found")
    return channel


def _mentioned_agents(content, agents):
    # Exact handles only: email addresses and longer handles must not trigger
    # a similarly named agent. Code snippets and quoted text are passive.
    prose = re.sub(r"```[\s\S]*?```|`[^`\n]*`|(?m:^>.*$)", "", content)
    return [name for name in agents if re.search(r"(?<![\w@])@" + re.escape(name) + r"(?![\w@-]|\.[\w-])", prose)]


@router.get("")
def list_issues(
    network: str,
    q: str = Query("", max_length=240),
    status: Optional[IssueStatus] = None,
    assigned_to_me: bool = False,
    # One assignee ("human:<email>" or "openagents:<agent>"), or "none" for unassigned.
    assignee: Optional[str] = Query(None, max_length=320),
    active_only: bool = False,
    kanban: bool = False,
    per_column: bool = False,
    board: Optional[str] = Query(None, max_length=64),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization)
    if per_column and (not kanban or board is None):
        raise HTTPException(422, "Column pagination requires a Kanban board")
    assignees = []
    user = None
    if assigned_to_me:
        user = resolve_current_user(db, authorization)
        if user:
            assignees.append(f"human:{user.email.lower()}")
    if assignee and assignee != "none":
        assignees.append(assignee.strip().lower())
    filters = IssueFilter(board, status, active_only, tuple(assignees), q.strip(), unassigned=assignee == "none")
    query = IssueLaneQuery(filters, offset, limit) if kanban and per_column else IssueListQuery(filters, offset, limit, kanban)
    with http_issues(db, workspace.id) as operations:
        page = operations.search_issues(query, sign_in_required=assigned_to_me and not user)
        counts, links = operations.list_details([issue.id for issue in page.issues])
    from app.services.visibility import hidden_channel_names
    viewer = _viewer(db, workspace, x_workspace_token, authorization)
    hidden = hidden_channel_names(db, str(workspace.id), viewer)
    linked = {}
    for issue_id, channel_name in links:
        if channel_name not in hidden:
            linked.setdefault(issue_id, []).append(channel_name)
    may_drag = kanban and verify_workspace_access(workspace, x_workspace_token, authorization, db, min_role="member")
    actor = issue_viewer(viewer)
    return success_response({
        "issues": [
            _serialize(issue) | {"comment_count": counts.get(issue.id, 0), "linked_channels": linked.get(issue.id, []),
                                 **({"can_drag": bool(may_drag)} if kanban else {}),
                                 "can_delete": may_delete_issue(actor, issue)}
            for issue in page.issues
        ],
        "next_offset": page.next_offset,
        **({"next_in_column": page.next_in_column} if kanban and per_column else {}),
    })


@router.get("/board-version")
def board_version(network: str, board: str, db: Session = Depends(get_db),
                  x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    """Cheap polling hint when the live stream is unavailable."""
    workspace = _access(network, db, x_workspace_token, authorization)
    with http_issues(db, workspace.id) as operations:
        count, latest = operations.board_version(board)
    return success_response({"version": f"{count}/{latest.isoformat() if latest else ''}"})


@router.post("")
def create_issue(
    body: CreateIssueRequest,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    actor, actor_name = _actor(db, authorization, body.source, body.source_name)
    channel = (
        _visible_channel(db, workspace, _viewer(db, workspace, x_workspace_token, authorization), body.channel_name)
        if body.channel_name else None
    )
    viewer = _viewer(db, workspace, x_workspace_token, authorization)
    draft = IssueDraft(body.title, body.description, body.board_id, body.assignee,
                       tuple(body.knowledge_ids), tuple(body.file_ids), str(channel.id) if channel else None)
    with http_issues(db, workspace.id) as operations:
        issue = operations.open_issue(IssueAuthor(actor, actor_name), draft, issue_attachment_reader(viewer))
    return success_response(_serialize(issue))


@router.get("/labels")
def list_issue_labels(
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization)
    with http_issues(db, workspace.id) as operations:
        labels = operations.list_labels()
    return success_response({"labels": labels})


@router.get("/boards")
def list_issue_boards(
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """The default Team issues board first, then extra boards oldest first."""
    workspace = _access(network, db, x_workspace_token, authorization)
    viewer = _viewer(db, workspace, x_workspace_token, authorization)
    with http_issues(db, workspace.id) as operations:
        boards, counts = operations.list_boards()
    actor = issue_viewer(viewer)
    return success_response({"boards": [
        {"id": TEAM_BOARD, "name": TEAM_NAME, "default": True, "active_count": counts.get(None, 0),
         "can_manage": False},
        *({"id": board.id, "name": board.name, "default": False, "active_count": counts.get(board.id, 0),
           "created_by": board.created_by, "can_manage": may_manage_board(actor, board)} for board in boards),
    ]})


@router.post("/boards")
def create_issue_board(
    body: BoardRequest,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    viewer = _viewer(db, workspace, x_workspace_token, authorization)
    with http_issues(db, workspace.id) as operations:
        board = operations.create_board(issue_viewer(viewer), body.name)
    return success_response({"id": board.id, "name": board.name, "default": False, "active_count": 0,
                             "created_by": board.created_by, "can_manage": True})


@router.patch("/boards/{board_id}")
def rename_issue_board(
    board_id: str,
    body: BoardRequest,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    viewer = _viewer(db, workspace, x_workspace_token, authorization)
    with http_issues(db, workspace.id) as operations:
        board = operations.rename_board(issue_viewer(viewer), board_id, body.name)
    return success_response({"id": board.id, "name": board.name})


@router.delete("/boards/{board_id}")
def delete_issue_board(
    board_id: str,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Delete a board. Its issues are kept and move to Team issues."""
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    viewer = issue_viewer(_viewer(db, workspace, x_workspace_token, authorization))
    with http_issues(db, workspace.id) as operations:
        moved = operations.delete_board(viewer, board_id)
    return success_response({"id": board_id, "deleted": True, "moved_issues": moved})


@router.get("/{issue_id}")
def get_issue(
    issue_id: str,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization)
    viewer = _viewer(db, workspace, x_workspace_token, authorization)
    with http_issues(db, workspace.id) as operations:
        issue, linked = operations.read_issue(issue_id)
        channels = [room for room in linked if _can_see(db, workspace, viewer, room.name)]
        latest, discussion, approvals, participants = operations.discussion(issue, channels)
    _attach_comment_files(db, workspace, viewer, discussion)
    from app.services.approvals import serialize_with_owner
    for approval in approvals:
        discussion.append({"id": approval.id, "author": "system:approval", "author_name": "Approval",
                           "kind": "approval", "content": approval.action, "source_event_id": None,
                           "created_at": _iso(approval.created_at), "approval": serialize_with_owner(db, approval)})
    discussion.sort(key=lambda item: (item["created_at"], item["id"]))
    from app.services.thread_agent_requests import issue_request_access
    people = [dict(person) for person in participants]
    for person in people:
        if not person["source"].startswith("openagents:"):
            continue
        member = db.get(WorkspaceMember, (str(workspace.id), person["source"].split(":", 1)[1]))
        owner = member.owner_email if member else None
        user = db.execute(select(User).where(User.email == owner)).scalar_one_or_none() if owner else None
        person.update(owner_email=owner, owner_name=(user.display_name if user else None),
                      request_access=issue_request_access(db, workspace.id, issue, member, viewer.email))
    sharing = db.get(IssueAgentSharing, (issue.id, viewer.email)) if viewer.email else None
    return success_response(_serialize(issue) | _context_metadata(db, workspace, viewer, issue) | {
        "participants": people,
        "comments": discussion,
        "agent_sharing_mode": sharing.mode if sharing else "no",
        "can_delete": may_delete_issue(issue_viewer(viewer), issue),
        "threads": [{"channel_name": room.name, "title": room.title or room.name, "status": room.status,
                     "agents": [p.agent_name for p in room.participants], "latest_reply": latest.get(room.name)}
                    for room in channels],
    })


@router.patch("/{issue_id}")
def update_issue(
    issue_id: str,
    body: UpdateIssueRequest,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    fields = frozenset(body.model_fields_set)
    change = IssueChange(fields, **body.model_dump(exclude={"source", "source_name"}))
    author = _issue_author(db, authorization, body.source, body.source_name)
    actor, reader = IssueViewer(), None
    if author is not None:
        admin = False
        if fields & {"due_date", "assignee"}:
            admin = issue_viewer(_viewer(db, workspace, x_workspace_token, authorization)).admin
        user = resolve_current_user(db, authorization) if "due_date" in fields else None
        actor = IssueViewer(user.email if user else None, admin)
        if body.knowledge_ids is not None or body.file_ids is not None:
            reader = issue_attachment_reader(_viewer(db, workspace, x_workspace_token, authorization))
    with http_issues(db, workspace.id) as operations:
        result = operations.update_issue(issue_id, author, actor, change, reader)
    return success_response(_serialize(result))


@router.post("/{issue_id}/move")
def move_card(issue_id: str, body: MoveCardRequest, network: str, db: Session = Depends(get_db),
              x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    move = CardMove(body.board, body.status, body.before)
    author = _issue_author(db, authorization, body.source, body.source_name)
    with http_issues(db, workspace.id) as operations:
        result = operations.move_card(issue_id, author, move)
    return success_response(_serialize(result))


@router.delete("/{issue_id}")
def delete_issue(
    issue_id: str,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Delete an issue together with the agent threads it started.

    Ordinary threads that were only linked to the issue stay. Kanban tasks
    keep their cards and just lose the link.
    """
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    viewer = issue_viewer(_viewer(db, workspace, x_workspace_token, authorization))
    with http_issues(db, workspace.id) as operations:
        operations.delete_issue(issue_id, viewer)
    return success_response({"id": issue_id, "deleted": True})


@router.post("/{issue_id}/comments")
def add_comment(
    issue_id: str,
    body: CommentRequest,
    network: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    issue = _issue(db, workspace, issue_id, lock=True)
    actor, actor_name = _actor(db, authorization, body.source, body.source_name)
    content, kind = body.content.strip(), "comment"
    sharer = actor
    if body.source_event_id:
        event = EventStore(db, workspace.id, Service()).get_events(ReceiptId(body.source_event_id)).get(body.source_event_id)
        if event and (event.target or "").startswith("channel/") and not _can_see(
            db, workspace, _viewer(db, workspace, x_workspace_token, authorization),
            event.target[len("channel/"):],
        ):
            event = None
        names = {c.name for c in _linked_channels(db, issue)}
        if (
            not event
            or event.network_id != workspace.id
            or event.target not in {f"channel/{n}" for n in names}
            or event.type != "workspace.message.posted"
            or not event.source.startswith("openagents:")
            or (event.payload or {}).get("message_type", "chat") != "chat"
        ):
            raise HTTPException(
                404, "Agent reply not found in this issue's linked work"
            )
        existing = db.execute(
            select(IssueComment).where(
                IssueComment.issue_id == issue.id,
                IssueComment.source_event_id == event.id,
            )
        ).scalar_one_or_none()
        if existing:
            return success_response(_comment(existing))
        content, actor, kind = (
            (event.payload or {}).get("content", "").strip(),
            event.source,
            "result",
        )
        actor_name = event.source.removeprefix("openagents:")
    file_ids = []
    if body.file_ids:
        if kind != "comment" or not actor.startswith("human:"):
            raise HTTPException(422, "Only human comments can attach files")
        _, file_ids = _validate_context(db, workspace,
            _viewer(db, workspace, x_workspace_token, authorization), [], body.file_ids)
    if not content and not file_ids:
        raise HTTPException(422, "Comment cannot be empty")
    targets = []
    if kind == "comment" and actor.startswith("human:"):
        viewer = _viewer(db, workspace, x_workspace_token, authorization)
        visible = [c for c in _linked_channels(db, issue) if _can_see(db, workspace, viewer, c.name)]
        roster = {p["source"].removeprefix("openagents:") for p in _participants(db, issue, visible) if p["source"].startswith("openagents:")}
        active = db.execute(select(WorkspaceMember.agent_name).where(
            WorkspaceMember.workspace_id == workspace.id, WorkspaceMember.status != "removed",
            WorkspaceMember.agent_name.in_(roster),
        )).scalars()
        targets = _mentioned_agents(content, sorted(active))
        if targets and issue.status == "closed":
            raise HTTPException(409, "Reopen the issue before asking an agent to work")
    reply_channel = None
    if body.reply_to_event_id:
        event = EventStore(db, workspace.id, Service()).get_events(ReceiptId(body.reply_to_event_id)).get(body.reply_to_event_id)
        if kind != "comment" or not actor.startswith("human:"):
            raise HTTPException(422, "Only human comments can reply to agent work")
        reply_channel = next((c for c in visible if event and event.target == f"channel/{c.name}"), None)
        if (not event or event.network_id != workspace.id or not reply_channel
                or event.type != "workspace.message.posted" or not event.source.startswith("openagents:")
                or (event.payload or {}).get("message_type", "chat") != "chat"):
            raise HTTPException(404, "Agent reply not found in this issue's linked work")
        if reply_channel.status != "active" or reply_channel.service_id:
            raise HTTPException(409, "This thread cannot receive replies")
        if not targets or not set(targets).issubset({p.agent_name for p in reply_channel.participants}):
            raise HTTPException(422, "Mention an agent in the thread you are replying to")
    elif targets:
        # A direct mention continues the most recently active accessible work
        # with these agents. Never select another viewer's hidden thread.
        candidates = [c for c in visible if c.status == "active" and not c.service_id
                      and set(targets).issubset({p.agent_name for p in c.participants})]
        reply_channel = max(candidates, key=lambda c: (c.last_event_at or 0, c.created_at, c.name), default=None)
    if body.knowledge_ids:
        if kind != "comment" or not actor.startswith("human:"):
            raise HTTPException(422, "Only human requests can attach knowledge context")
        from types import SimpleNamespace
        from app.routers.tasks import _context_block
        knowledge_ids, _ = _validate_context(db, workspace,
            _viewer(db, workspace, x_workspace_token, authorization), body.knowledge_ids, [])
        # Preserve request-specific context in the discussion and kickoff without
        # changing the issue's default context or treating document titles as mentions.
        content += _context_block(db, str(workspace.id), SimpleNamespace(issue_id=None, knowledge_ids=knowledge_ids))
    comment = _add_comment(
        db, issue, actor, content, kind, body.source_event_id, author_name=actor_name
    )
    comment.file_ids = file_ids
    if kind == "comment" and actor.startswith("human:"):
        _notify_issue_activity(db, workspace, issue, actor, actor_name, body.content, "commented on")
    elif kind == "result":
        signals = legacy_issue_signals()
        signals.signal_issue_people(db, workspace, issue, sharer, signals.issue_followers(issue), "issue",
                                   f"{actor_name} shared a result in {issue.title}", signals.issue_snippet(content))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Concurrent attempts to share the same result are idempotent.
        if not body.source_event_id:
            raise
        comment = db.execute(
            select(IssueComment).where(
                IssueComment.issue_id == issue_id,
                IssueComment.source_event_id == body.source_event_id,
            )
        ).scalar_one_or_none()
        if comment is None:
            raise
    result = _comment(comment)
    if targets:
        from app.services.thread_agent_requests import issue_request_access
        allowed_targets = []
        for name in targets:
            member = db.get(WorkspaceMember, (str(workspace.id), name))
            if not viewer.machine and issue_request_access(db, workspace.id, issue, member, actor.removeprefix("human:")) == "no":
                owner_email = member.owner_email if member else None
                owner_user = db.execute(select(User).where(User.email == owner_email)).scalar_one_or_none() if owner_email else None
                owner = (owner_user.display_name if owner_user else None) or owner_email or "the owner"
                result["dispatch_error"] = f"Your comment was posted, but {name} wasn’t asked to work. Ask {owner} to enable sharing or require approval in this issue’s Details."
            else:
                allowed_targets.append(name)
        targets = allowed_targets
    if targets:
        try:
            if reply_channel:
                result["channel_name"] = _continue_issue_work(db, workspace, issue, reply_channel, actor, actor_name, targets, content, background_tasks, file_ids)
            else:
                result["channel_name"] = _start_issue_work(db, workspace, issue, actor, actor_name, targets, content, background_tasks, file_ids)
        except Exception:
            # The comment is saved. Do not encourage reposting it (which could
            # create duplicate work); expose delivery failure separately.
            logging.getLogger(__name__).exception("Issue comment saved but agent dispatch failed")
            result["dispatch_error"] = "Your comment was saved, but the agent request could not be delivered. Check the linked work before trying again."
    return success_response(result)


@router.post("/{issue_id}/links")
def link_thread(
    issue_id: str,
    body: LinkThreadRequest,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    issue = _issue(db, workspace, issue_id, lock=True)
    viewer = _viewer(db, workspace, x_workspace_token, authorization)
    legacy_issue_discussion().link_issue_room(db, issue, _visible_channel(db, workspace, viewer, body.channel_name))
    db.commit()
    return success_response({"linked": True})


def _comment_attachments(db, workspace, file_ids):
    from types import SimpleNamespace
    from app.routers.tasks import _task_attachments
    return _task_attachments(db, str(workspace.id), SimpleNamespace(issue_id=None, file_ids=file_ids)) if file_ids else []


def _continue_issue_work(db, workspace, issue, channel, actor, actor_name, agents, content, background_tasks, file_ids=()):
    attachments = _comment_attachments(db, workspace, list(file_ids))
    sent = try_stage_message_blocking(Event(
        type="workspace.message.posted", source=actor, target=f"channel/{channel.name}",
        payload={"content": content, "message_type": "chat", "sender_name": actor_name,
                 **({"attachments": attachments} if attachments else {}),
                 "sender_email": actor.removeprefix("human:") if "@" in actor else None},
        metadata={"target_agents": agents},
    ), workspace, db, token=workspace.password_hash)
    if sent is None:
        raise HTTPException(502, "Could not deliver the reply to the linked thread")
    db.commit()
    db.refresh(issue, with_for_update=True)
    if issue.status == "open":
        issue.set_status("in_progress")
    db.commit()
    from app.services.cloud_agent import invoke_cloud_agents
    background_tasks.add_task(invoke_cloud_agents, str(workspace.id), {
        "id": str(sent.id), "type": sent.type, "source": sent.source,
        "target": sent.target, "payload": sent.payload, "metadata": sent.metadata,
    })
    return channel.name


def _start_issue_work(db, workspace, issue, actor, actor_name, agents, instruction, background_tasks, file_ids=()):
    # New work threads are workspace-visible. Include the same projected
    # replies shown in the issue, but never copy private linked-thread content
    # into that wider audience. Explicitly shared result comments are public.
    from app.services.access_model import resource_for_channel
    channels = [channel for channel in _linked_channels(db, issue)
                if not channel.service_id and resource_for_channel(channel).visibility == "public"]
    comments = legacy_issue_discussion().discussion_entries(db, issue, channels, limit=20)
    discussion = "\n\n".join(
        f"{comment['author_name'] or comment['author']} ({comment['author']}): "
        f"{comment['content'][:4000]}{' [truncated]' if len(comment['content']) > 4000 else ''}"
        for comment in comments
    )
    name = f"issue-work-{uuid.uuid4().hex[:12]}"
    # Anyone who can read the issue can follow its work in the public room.
    created = stage_trusted_room(db, workspace, token=workspace.password_hash, source=actor, creation={
        "name": name, "title": issue.title, "participants": agents, "visibility": "public",
        **({"owner_email": actor.split(":", 1)[1]} if actor.startswith("human:") and "@" in actor else {}),
    })
    if created is None:
        raise HTTPException(502, "Could not create the agent thread")
    db.commit()
    channel = _channel(db, workspace, name)
    legacy_issue_discussion().link_issue_room(db, issue, channel)
    db.commit()
    from types import SimpleNamespace
    from app.routers.tasks import _context_block, _task_attachments
    context = SimpleNamespace(issue_id=issue.id, knowledge_ids=[], file_ids=list(file_ids))
    attachments = _task_attachments(db, str(workspace.id), context)
    kickoff = Event(
        type="workspace.message.posted",
        source=actor,
        target=f"channel/{name}",
        payload={
            "content": (
                f"{' '.join('@' + a for a in agents)}\n\nRequested work: {instruction.strip()}\n\n"
                f"Issue: {issue.title}\n{issue.description[:20000]}\n\nRecent discussion:\n{discussion}\n\n"
                f"{_context_block(db, str(workspace.id), SimpleNamespace(issue_id=None, knowledge_ids=issue.knowledge_ids))}\n\n"
                "Post your findings or deliverable here for the team to review. "
                "The issue stays open until the team decides it is resolved."
            ),
            "message_type": "chat",
            **({"attachments": attachments} if attachments else {}),
            "sender_email": actor.removeprefix("human:") if "@" in actor else None,
            "sender_name": actor_name,
        },
        metadata={"target_agents": agents},
    )
    sent = try_stage_message_blocking(kickoff, workspace, db, token=workspace.password_hash)
    if sent is None:
        raise HTTPException(
            502,
            "Thread created, but the request could not be delivered. Open the linked thread to retry.",
        )
    db.commit()
    db.refresh(issue, with_for_update=True)
    if issue.status == "open":
        issue.set_status("in_progress")
    db.commit()
    from app.services.cloud_agent import invoke_cloud_agents
    background_tasks.add_task(invoke_cloud_agents, str(workspace.id), {
        "id": str(sent.id), "type": sent.type, "source": sent.source,
        "target": sent.target, "payload": sent.payload, "metadata": sent.metadata,
    })
    return name


@router.post("/{issue_id}/participants")
def add_participants(
    issue_id: str,
    body: AddParticipantsRequest,
    network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    issue = _issue(db, workspace, issue_id, lock=True)
    participants = {p["source"]: p for p in (issue.participants or [])}
    signals = legacy_issue_signals()
    already = signals.issue_followers(issue)
    # Validate the entire selection before changing the saved roster. Adding
    # an agent here is passive: only the explicit start-work endpoint routes it.
    for person in body.participants:
        identity = person.id.strip()
        if person.kind == "human":
            identity = identity.lower()
            member = db.execute(select(User).join(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == workspace.id,
                func.lower(User.email) == identity,
            )).scalar_one_or_none()
            source = f"human:{identity}"
        else:
            from app.services.personal_assistant import require_group_agent
            require_group_agent(db, workspace.id, identity)
            member = db.execute(select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == workspace.id,
                WorkspaceMember.agent_name == identity,
                WorkspaceMember.status != "removed",
            )).scalar_one_or_none()
            source = f"openagents:{identity}"
        if member is None:
            raise HTTPException(422, "Choose an existing workspace member or agent")
        participants[source] = {"source": source, "name": member.display_name or identity}
    issue.participants = list(participants.values())
    issue.updated_at = datetime.now(timezone.utc)
    user = resolve_current_user(db, authorization)
    actor = f"human:{user.email}" if user else "human:user"
    actor_name = (user.display_name or user.email) if user else "Someone"
    signals.signal_issue_people(db, workspace, issue, actor, signals.issue_followers(issue) - already, "issue",
                               f"{actor_name} added you to {issue.title}", signals.issue_snippet(issue.description))
    db.commit()
    return success_response({"participants": issue.participants})


@router.post("/{issue_id}/participants/remove")
def remove_participant(
    issue_id: str, body: ParticipantRequest, network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    issue = _issue(db, workspace, issue_id, lock=True)
    if body.kind != "agent":
        raise HTTPException(422, "Only agents can be removed from an issue")
    source = f"openagents:{body.id.strip()}"
    participants = {p["source"]: p for p in (issue.participants or [])}
    # A tombstone prevents historical comments/threads re-adding this agent.
    # Existing work and discussion remain intact. Re-adding clears it.
    participants[source] = {"source": source, "name": body.id.strip(), "removed": True}
    issue.participants = list(participants.values())
    issue.updated_at = datetime.now(timezone.utc)
    db.commit()
    return success_response({"removed": True})


class IssueAgentSharingPatch(BaseModel):
    mode: Literal["no", "yes", "approval"]


@router.patch("/{issue_id}/my-agent-sharing")
def update_issue_agent_sharing(issue_id: str, network: str, body: IssueAgentSharingPatch,
        db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None),
        authorization: Optional[str] = Header(None)):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    issue = _issue(db, workspace, issue_id, lock=True)
    user = resolve_current_user(db, authorization)
    if not user:
        raise HTTPException(403, "Sign in to manage sharing of your agents")
    setting = db.get(IssueAgentSharing, (issue.id, user.email))
    if setting is None:
        setting = IssueAgentSharing(issue_id=issue.id, owner_email=user.email)
        db.add(setting)
    setting.mode = body.mode
    # Saving this personal preference also joins the person to the issue.
    roster = {p["source"]: p for p in issue.participants or []}
    roster[f"human:{user.email}"] = {"source": f"human:{user.email}", "name": user.display_name or user.email}
    issue.participants = list(roster.values())
    db.commit()
    return success_response({"mode": setting.mode})
