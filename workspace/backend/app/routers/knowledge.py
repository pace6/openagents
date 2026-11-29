# -*- coding: utf-8 -*-
"""
Knowledge base endpoints — shared markdown documents for the workspace.

POST   /v1/knowledge                  Create a knowledge entry
GET    /v1/knowledge                  List knowledge entries
GET    /v1/knowledge/{entry_id}       Read entry with content
GET    /v1/knowledge/by-slug/{slug}   Read entry by slug
PUT    /v1/knowledge/{entry_id}       Update entry
DELETE /v1/knowledge/{entry_id}       Soft-delete entry
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import KnowledgeEntry, KnowledgeFolder, Workspace
from app.response import ResponseCode, json_response, success_response
from app.routers.network import (
    _emit_event,
    _resolve_workspace,
    _verify_workspace_access,
)
from app.services import knowledge_write
from app.services.access_model import (
    agent_name_from_source,
    can_read_knowledge,
    filter_knowledge,
    resource_for_knowledge,
    resource_meta,
)
from app.services.knowledge_write import Refused
from app.services.visibility import resolve_viewer
from app.storage import get_file_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Knowledge"])


# ---------------------------------------------------------------------------
# Permission model (v1.1): owner + visibility on every entry. The writes and
# their checks are in app/services/knowledge_write.py, shared with the bots.
# ---------------------------------------------------------------------------

def _viewer_for(db, workspace, token, authorization, source=None):
    return resolve_viewer(db, workspace, token, authorization, agent_name=agent_name_from_source(source))


def _meta(db, workspace_id, viewer, entry: KnowledgeEntry) -> dict:
    return resource_meta(db, str(workspace_id), viewer, resource_for_knowledge(entry))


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


@router.get("/knowledge-folders")
def list_knowledge_folders(network: str = Query(...), db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    folders = db.execute(select(KnowledgeFolder.path).where(KnowledgeFolder.workspace_id == str(workspace.id)).order_by(KnowledgeFolder.path)).scalars().all()
    return success_response({"folders": list(folders)})


@router.post("/knowledge-folders")
def create_knowledge_folder(body: CreateKnowledgeFolderRequest, db: Session = Depends(get_db),
    x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")
    from app.access import verify_workspace_access
    if not verify_workspace_access(workspace, x_workspace_token, authorization, db, min_role="member"):
        raise HTTPException(403, "Only workspace members can create folders")
    try:
        path = knowledge_write.folder_path(body.path)
        if not path:
            raise HTTPException(400, "Enter a folder name")
        workspace_id = str(workspace.id)
        knowledge_write.require_folder(db, workspace_id, path.rpartition("/")[0])
    except Refused as r:
        return _refused(r)
    # Serialize folder creation so concurrent requests for the same path are idempotent.
    db.execute(select(Workspace).where(Workspace.id == workspace_id).with_for_update()).scalar_one()
    if not db.get(KnowledgeFolder, (workspace_id, path)):
        db.add(KnowledgeFolder(workspace_id=workspace_id, path=path))
        db.commit()
    return success_response({"path": path})


def _serialize(entry: KnowledgeEntry, meta: Optional[dict] = None) -> dict:
    return {
        **(meta or {}),
        "id": entry.id,
        "slug": entry.slug,
        "folder_path": entry.folder_path or "",
        "path": "/" + "/".join(filter(None, [entry.folder_path, entry.slug])),
        "title": entry.title,
        "description": entry.description,
        "content_size": entry.content_size,
        "storage_key": entry.storage_key,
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

    ws_id = str(workspace.id)
    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
    try:
        entry, event = knowledge_write.create(
            db, ws_id, _viewer, title=body.title, content=body.content, folder=body.folder_path,
            description=body.description, source=body.source or "human:user", visibility=body.visibility,
        )
    except Refused as r:
        return _refused(r)
    await _emit_event(event, workspace, db, token=x_workspace_token)

    result = _serialize(entry, _meta(db, ws_id, _viewer, entry))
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

    ws_id = str(workspace.id)
    query = select(KnowledgeEntry).where(KnowledgeEntry.workspace_id == ws_id)
    if status:
        query = query.where(KnowledgeEntry.status == status)
    query = query.order_by(KnowledgeEntry.updated_at.desc())

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    if _viewer.machine:
        rows = db.execute(query.offset(offset).limit(limit)).scalars().all()
        total = db.execute(
            select(func.count(KnowledgeEntry.id)).where(
                KnowledgeEntry.workspace_id == ws_id,
                KnowledgeEntry.status == (status or "active"),
            )
        ).scalar() or 0
    else:
        visible = filter_knowledge(db, ws_id, _viewer, db.execute(query).scalars().all())
        total = len(visible)
        rows = visible[offset:offset + limit]

    return success_response({
        "entries": [_serialize(e, _meta(db, ws_id, _viewer, e)) for e in rows],
        "total": total,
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
    entry = db.execute(
        select(KnowledgeEntry).where(KnowledgeEntry.id == entry_id, KnowledgeEntry.status == "active")
    ).scalar_one_or_none()
    if not entry:
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")

    workspace = db.execute(
        select(Workspace).where(Workspace.id == entry.workspace_id)
    ).scalar_one_or_none()
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Workspace not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    if not can_read_knowledge(db, str(workspace.id), _viewer, entry):
        return json_response(ResponseCode.FORBIDDEN, "No access to this knowledge entry")

    content = ""
    if entry.storage_key:
        store = get_file_store()
        try:
            content = store.read(entry.storage_key).decode("utf-8")
        except FileNotFoundError:
            content = ""

    result = _serialize(entry, _meta(db, workspace.id, _viewer, entry))
    result["content"] = content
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

    ws_id = str(workspace.id)
    entry = db.execute(
        select(KnowledgeEntry).where(
            KnowledgeEntry.workspace_id == ws_id,
            KnowledgeEntry.slug == slug,
            KnowledgeEntry.status == "active",
        )
    ).scalar_one_or_none()
    if not entry:
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    if not can_read_knowledge(db, ws_id, _viewer, entry):
        return json_response(ResponseCode.FORBIDDEN, "No access to this knowledge entry")

    content = ""
    if entry.storage_key:
        store = get_file_store()
        try:
            content = store.read(entry.storage_key).decode("utf-8")
        except FileNotFoundError:
            content = ""

    result = _serialize(entry, _meta(db, ws_id, _viewer, entry))
    result["content"] = content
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
    entry = db.execute(
        select(KnowledgeEntry).where(
            KnowledgeEntry.id == entry_id,
            KnowledgeEntry.status == "active",
        )
    ).scalar_one_or_none()
    if not entry:
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")

    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")

    ws_id = str(workspace.id)
    if str(entry.workspace_id) != ws_id:
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
    try:
        event = knowledge_write.update(
            db, ws_id, entry, _viewer, source=body.source or "human:user", title=body.title,
            content=body.content, description=body.description, folder=body.folder_path,
            visibility=body.visibility,
        )
    except Refused as r:
        return _refused(r)
    await _emit_event(event, workspace, db, token=x_workspace_token)

    result = _serialize(entry, _meta(db, ws_id, _viewer, entry))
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
    entry = db.execute(
        select(KnowledgeEntry).where(
            KnowledgeEntry.id == entry_id,
            KnowledgeEntry.status == "active",
        )
    ).scalar_one_or_none()
    if not entry:
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")

    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid credentials")

    if str(entry.workspace_id) != str(workspace.id):
        return json_response(ResponseCode.NOT_FOUND, "Knowledge entry not found")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    try:
        event = knowledge_write.delete(db, str(workspace.id), entry, _viewer, source="human:user")
    except Refused as r:
        return _refused(r)
    await _emit_event(event, workspace, db, token=x_workspace_token)

    return success_response({"id": entry_id, "status": "deleted"})
