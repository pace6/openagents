# -*- coding: utf-8 -*-
"""
Knowledge base endpoints — shared markdown documents for the workspace.

POST   /v1/knowledge                  Create a knowledge entry
GET    /v1/knowledge                  List knowledge entries
GET    /v1/knowledge/{entry_id}       Read entry with content
GET    /v1/knowledge/by-slug/{slug}   Read entry by slug
PUT    /v1/knowledge/{entry_id}       Update entry
DELETE /v1/knowledge/{entry_id}       Soft-delete entry (to the trash)
POST   /v1/knowledge/{entry_id}/restore   Bring an entry back from the trash
GET    /v1/knowledge?status=deleted   The trash
GET    /v1/knowledge-folders          List folders
POST   /v1/knowledge-folders          Create a folder
PATCH  /v1/knowledge-folders          Rename or move a folder
DELETE /v1/knowledge-folders          Delete an empty folder
"""

from dataclasses import asdict
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.boundary.knowledge import knowledge_reader, knowledge_reads, knowledge_writes
from app.business.access import WorkspaceCredentials
from app.business.knowledge import Entry
from app.business.knowledge_writes import EntryCreation, EntryEdit, Refused
from app.database import get_db
from app.models import Workspace
from app.response import ResponseCode, json_response, success_response
from app.routers.network import (
    _resolve_workspace,
    _verify_workspace_access,
)
from app.services.access_model import agent_name_from_source
from app.services.visibility import resolve_viewer

router = APIRouter(prefix="/v1", tags=["Knowledge"])


# ---------------------------------------------------------------------------
# Resolve the caller before handing an entry write to Knowledge.
# ---------------------------------------------------------------------------

def _viewer_for(db, workspace, token, authorization, source=None):
    return resolve_viewer(db, workspace, token, authorization, agent_name=agent_name_from_source(source))


def _refused(r: Refused):
    if r.plain:
        raise HTTPException(r.status, r.message)
    return json_response(ResponseCode(r.status), r.message)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class CreateKnowledgeRequest(BaseModel):
    network: str
    title: str
    folder_path: str = ""
    content: str
    description: Optional[str] = None
    source: Optional[str] = "human:user"
    visibility: Optional[str] = None     # private | public | None = default


class UpdateKnowledgeRequest(BaseModel):
    network: str
    folder_path: Optional[str] = None
    title: Optional[str] = None
    content: Optional[str] = None
    description: Optional[str] = None
    source: Optional[str] = "human:user"
    visibility: Optional[str] = None     # private | public (owner / admin)


class CreateKnowledgeFolderRequest(BaseModel):
    network: str
    path: str


class RenameKnowledgeFolderRequest(BaseModel):
    network: str
    path: str
    new_path: str
    source: Optional[str] = "human:user"


class RestoreKnowledgeRequest(BaseModel):
    network: str
    source: Optional[str] = "human:user"


@router.get("/knowledge-folders")
def list_knowledge_folders(network: str = Query(...), db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    with knowledge_reads(db, workspace.id) as knowledge:
        folders = knowledge.folders()
    return success_response({"folders": folders})


@router.post("/knowledge-folders")
def create_knowledge_folder(body: CreateKnowledgeFolderRequest, db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    credentials = WorkspaceCredentials(x_workspace_token, authorization)
    try:
        with knowledge_writes(db, workspace) as writes:
            path = writes.create_folder(credentials, body.path)
    except Refused as error:
        return _refused(error)
    return success_response({"path": path})


@router.patch("/knowledge-folders")
async def rename_knowledge_folder(body: RenameKnowledgeFolderRequest, db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    credentials = WorkspaceCredentials(x_workspace_token, authorization)
    try:
        with knowledge_writes(db, workspace) as writes:
            moved = writes.rename_folder(credentials, agent_name_from_source(body.source), body.path, body.new_path,
                                         body.source or "human:user")
    except Refused as error:
        return json_response(ResponseCode(error.status), error.message)
    return success_response({"path": moved.path, "updated": moved.count})


@router.delete("/knowledge-folders")
async def delete_knowledge_folder(network: str = Query(...), path: str = Query(...),
    source: Optional[str] = Query("human:user"), db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    credentials = WorkspaceCredentials(x_workspace_token, authorization)
    try:
        with knowledge_writes(db, workspace) as writes:
            deleted = writes.delete_folder(credentials, path, source or "human:user")
    except Refused as error:
        return json_response(ResponseCode(error.status), error.message)
    return success_response({"path": deleted, "status": "deleted"})


def _serialize(entry: Entry, meta: Optional[dict] = None) -> dict:
    return {
        **(meta or {}),
        "id": entry.id,
        "slug": entry.slug,
        "folder_path": entry.folder_path or "",
        "path": "/" + "/".join(filter(None, [entry.folder_path, entry.slug])),
        "title": entry.title,
        "description": entry.description,
        "content_size": entry.content_size,
        "storage_key": None,
        "created_by": entry.created_by,
        "updated_by": entry.updated_by,
        "status": entry.status,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
        "updated_at": entry.updated_at.isoformat() if entry.updated_at else None,
    }


# ---------------------------------------------------------------------------
# POST /v1/knowledge
# ---------------------------------------------------------------------------

@router.post("/knowledge")
async def create_knowledge(
    body: CreateKnowledgeRequest,
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    credentials = WorkspaceCredentials(x_workspace_token, authorization)
    viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
    draft = EntryCreation(body.title, body.content, body.folder_path, body.description, body.visibility)
    try:
        with knowledge_writes(db, workspace) as writes:
            created = writes.create_entry(str(workspace.id), viewer, credentials, draft, body.source or "human:user")
    except Refused as error:
        return _refused(error)
    result = _serialize(created.entry, asdict(created.metadata))
    result["content"] = body.content
    return success_response(result)


# ---------------------------------------------------------------------------
# GET /v1/knowledge
# Read handlers use synchronous DB/storage I/O and run in the threadpool.
# ---------------------------------------------------------------------------

@router.get("/knowledge")
def list_knowledge(
    network: str = Query(...),
    status: Optional[str] = Query("active"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")

    viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    with knowledge_reads(db, workspace.id) as knowledge:
        page = knowledge.list_entries(knowledge_reader(viewer), status, offset, limit)
    return success_response({
        "entries": [_serialize(view.entry, asdict(view.metadata)) for view in page.entries],
        "total": page.total,
    })


# ---------------------------------------------------------------------------
# GET /v1/knowledge/{entry_id}
# ---------------------------------------------------------------------------

@router.get("/knowledge/{entry_id}")
def get_knowledge(
    entry_id: str = Path(...),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    with knowledge_reads(db, None) as knowledge:
        entry = knowledge.locate_active(entry_id)
    if not entry:
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")

    workspace = db.execute(
        select(Workspace).where(Workspace.id == entry.workspace_id)
    ).scalar_one_or_none()
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Workspace not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")

    viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    with knowledge_reads(db, workspace.id) as knowledge:
        document = knowledge.read_entry(knowledge_reader(viewer), entry)
    if document is None:
        return json_response(ResponseCode.FORBIDDEN, "No access to this knowledge entry")

    result = _serialize(document.view.entry, asdict(document.view.metadata))
    result["content"] = document.content
    return success_response(result)


# ---------------------------------------------------------------------------
# GET /v1/knowledge/by-slug/{slug}
# ---------------------------------------------------------------------------

@router.get("/knowledge/by-slug/{slug}")
def get_knowledge_by_slug(
    slug: str = Path(...),
    network: str = Query(...),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")

    with knowledge_reads(db, workspace.id) as knowledge:
        entry = knowledge.entry_by_slug(slug)
        if entry is None:
            return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")
        viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
        document = knowledge.read_entry(knowledge_reader(viewer), entry)
    if document is None:
        return json_response(ResponseCode.FORBIDDEN, "No access to this knowledge entry")

    result = _serialize(document.view.entry, asdict(document.view.metadata))
    result["content"] = document.content
    return success_response(result)


# ---------------------------------------------------------------------------
# PUT /v1/knowledge/{entry_id}
# ---------------------------------------------------------------------------

@router.put("/knowledge/{entry_id}")
async def update_knowledge(
    body: UpdateKnowledgeRequest,
    entry_id: str = Path(...),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    with knowledge_writes(db) as writes:
        entry = writes.locate_active(entry_id)
    if entry is None:
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")
    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    credentials = WorkspaceCredentials(x_workspace_token, authorization)
    if entry.workspace_id != str(workspace.id):
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")
    viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
    draft = EntryEdit(body.title, body.content, body.description, body.folder_path, body.visibility)
    try:
        with knowledge_writes(db, workspace) as writes:
            edited = writes.edit_entry(str(workspace.id), viewer, credentials, entry, draft, body.source or "human:user")
    except Refused as error:
        return _refused(error)
    result = _serialize(edited.entry, asdict(edited.metadata))
    if body.content is not None:
        result["content"] = body.content
    return success_response(result)


# ---------------------------------------------------------------------------
# DELETE /v1/knowledge/{entry_id}
# ---------------------------------------------------------------------------

@router.delete("/knowledge/{entry_id}")
async def delete_knowledge(
    entry_id: str = Path(...),
    network: str = Query(...),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    with knowledge_writes(db) as writes:
        entry = writes.locate_active(entry_id)
    if entry is None:
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    credentials = WorkspaceCredentials(x_workspace_token, authorization)
    if entry.workspace_id != str(workspace.id):
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")
    viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    try:
        with knowledge_writes(db, workspace) as writes:
            writes.delete_entry(str(workspace.id), viewer, credentials, entry)
    except Refused as error:
        return _refused(error)
    return success_response({"id": entry_id, "status": "deleted"})


# ---------------------------------------------------------------------------
# POST /v1/knowledge/{entry_id}/restore
# ---------------------------------------------------------------------------

@router.post("/knowledge/{entry_id}/restore")
async def restore_knowledge(
    body: RestoreKnowledgeRequest,
    entry_id: str = Path(...),
    db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    credentials = WorkspaceCredentials(x_workspace_token, authorization)
    try:
        with knowledge_writes(db, workspace) as writes:
            entry = writes.locate_local(entry_id)
            if entry is None:
                return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")
            viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
            restored = writes.restore_entry(str(workspace.id), viewer, credentials, entry, body.source or "human:user")
    except Refused as error:
        return _refused(error)
    return success_response(_serialize(restored.entry, asdict(restored.metadata)))
