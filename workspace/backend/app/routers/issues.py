"""Shared issues: human discussion is independent of agent execution.

Only human comments mentioning an agent already on the issue start work.
Adding participants, ordinary discussion, and linking existing work stay passive.
"""

import re
from dataclasses import asdict
from datetime import date, timezone
from typing import Literal, Optional

from fastapi import BackgroundTasks, APIRouter, Depends, Header, HTTPException, Query
from pydantic_core import PydanticCustomError
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.access import resolve_current_user, verify_workspace_access
from app.database import get_db
from app.boundary.issues import (
    http_issue_discussions, http_issues, issue_access as _access, issue_attachment_reader,
    issue_author as _issue_author, issue_viewer, require_issue_author as _actor, resolve_issue_viewer as _viewer,
)
from app.business.issue_discussion import CommentDraft, ParticipantEntry
from app.business.issues import (
    TEAM_BOARD, TEAM_NAME, CardMove, IssueAuthor, IssueChange, IssueDraft, IssueFilter,
    IssueLaneQuery, IssueListQuery, IssueViewer, may_delete_issue, may_manage_board, normalized_board_name,
)
from app.response import success_response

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


def _iso(value):
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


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
    viewer = _viewer(db, workspace, x_workspace_token, authorization)
    reader = issue_attachment_reader(viewer)
    channel_id = None
    if body.channel_name:
        with http_issue_discussions(db, workspace.id) as operations:
            channel_id = str(operations.require_visible_room(reader, body.channel_name).id)
    draft = IssueDraft(body.title, body.description, body.board_id, body.assignee,
                       tuple(body.knowledge_ids), tuple(body.file_ids), channel_id)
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
    with http_issue_discussions(db, workspace.id) as operations:
        result = operations.read_discussion(issue_id, issue_attachment_reader(viewer))
    for item in result.comments:
        if "attachments" in item:
            item["attachments"] = [asdict(file) for file in item["attachments"]]
    from app.services.approvals import serialize_with_owner
    for approval in result.approvals:
        result.comments.append({"id": approval.id, "author": "system:approval", "author_name": "Approval",
                                "kind": "approval", "content": approval.action, "source_event_id": None,
                                "created_at": _iso(approval.created_at), "approval": serialize_with_owner(db, approval)})
    result.comments.sort(key=lambda item: (item["created_at"], item["id"]))
    return success_response(_serialize(result.issue) | {
        "attachments": [asdict(file) for file in result.attachments],
        "knowledge": [{"id": entry.id, "title": entry.title} for entry in result.knowledge],
        "participants": result.participants,
        "comments": result.comments,
        "agent_sharing_mode": result.sharing,
        "can_delete": may_delete_issue(issue_viewer(viewer), result.issue),
        "threads": [{"channel_name": room.name, "title": room.title or room.name, "status": room.status,
                     "agents": [member.agent_name for member in room.participants], "latest_reply": result.latest.get(room.name)}
                    for room in result.rooms],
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
    author = _issue_author(db, authorization, body.source, body.source_name)
    reader = issue_attachment_reader(_viewer(db, workspace, x_workspace_token, authorization))
    draft = CommentDraft(body.content, tuple(body.file_ids), tuple(body.knowledge_ids),
                         body.reply_to_event_id, "" if body.source_event_id == "" else None)
    with http_issue_discussions(db, workspace.id) as operations:
        receipt = (operations.copy_linked_result(issue_id, author, reader, body.source_event_id, draft)
                   if body.source_event_id else operations.comment(issue_id, author, reader, draft))
    result = receipt.comment
    if receipt.channel:
        result["channel_name"] = receipt.channel
    if receipt.dispatch_error:
        result["dispatch_error"] = receipt.dispatch_error
    if receipt.wake:
        from app.services.cloud_agent import invoke_cloud_agents
        wake = receipt.wake
        background_tasks.add_task(invoke_cloud_agents, str(workspace.id), {
            "id": str(wake.id), "type": wake.type, "source": wake.source,
            "target": wake.target, "payload": wake.payload, "metadata": wake.metadata,
        })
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
    reader = issue_attachment_reader(_viewer(db, workspace, x_workspace_token, authorization))
    with http_issue_discussions(db, workspace.id) as operations:
        operations.link_room(issue_id, reader, body.channel_name)
    return success_response({"linked": True})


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
    user = resolve_current_user(db, authorization)
    author = IssueAuthor(f"human:{user.email}", user.display_name or user.email) if user else IssueAuthor("human:user", "Someone")
    with http_issue_discussions(db, workspace.id) as operations:
        participants = operations.add_participants(issue_id, author, [ParticipantEntry(entry.kind, entry.id) for entry in body.participants])
    return success_response({"participants": participants})


@router.post("/{issue_id}/participants/remove")
def remove_participant(
    issue_id: str, body: ParticipantRequest, network: str,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None),
):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    with http_issue_discussions(db, workspace.id) as operations:
        operations.remove_agent(issue_id, ParticipantEntry(body.kind, body.id))
    return success_response({"removed": True})


class IssueAgentSharingPatch(BaseModel):
    mode: Literal["no", "yes", "approval"]


@router.patch("/{issue_id}/my-agent-sharing")
def update_issue_agent_sharing(issue_id: str, network: str, body: IssueAgentSharingPatch,
        db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None),
        authorization: Optional[str] = Header(None)):
    workspace = _access(network, db, x_workspace_token, authorization, write=True)
    user = resolve_current_user(db, authorization)
    person = IssueAuthor(f"human:{user.email}", user.display_name or user.email) if user else None
    with http_issue_discussions(db, workspace.id) as operations:
        operations.set_agent_sharing(issue_id, person, body.mode)
    return success_response({"mode": body.mode})
