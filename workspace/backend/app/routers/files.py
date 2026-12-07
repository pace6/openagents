# -*- coding: utf-8 -*-
"""
File storage endpoints — upload, list, download, delete shared files.

POST   /v1/files                 Upload a file (multipart or base64 JSON)
POST   /v1/files/upload           Upload into a folder, keeping the filename
GET    /v1/files                  List files in a workspace
GET    /v1/files/browse           Browse one folder: subfolders, files, counts
GET    /v1/files/{file_id}        Download a file
PUT    /v1/files/{file_id}/content  Save an edited markdown file
DELETE /v1/files/{file_id}        Soft-delete a file
POST   /v1/files/trash            Move files/folders to the trash
GET    /v1/files/trash            List the trash
POST   /v1/files/trash/restore    Restore trash entries
POST   /v1/files/trash/purge      Delete trash entries permanently
"""

import asyncio
import base64
import hashlib
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import case, func, select, update
from sqlalchemy.orm import Session

from app.business.owned_changes import FileChange, FileChangeKind
from app.boundary.owned_change_recording import record_file_change, stage_file_change
from app.config import config
from app.database import get_db
from app.file_types import FILTER_GROUPS, KIND_GROUPS, kind_for, video_type
from app.net_security import OUTBOUND_USER_AGENT
from app.models import FileRecord, Node, User, Workspace
from app.response import ResponseCode, json_response, success_response
from app.services.message_staging import try_stage_message
from app.routers.network import (
    _resolve_workspace,
    _verify_workspace_access,
)
from app.services.access_model import (
    agent_name_from_source,
    allowed,
    can_manage,
    can_read_file,
    filter_files,
    file_read_clause,
    file_metadata_many,
    normalize_visibility,
    resource_for_file,
    resource_meta,
)
from app.services import files_write
from app.services.files_write import (
    CONFLICT_MODES,
    KEEP_FILE,
    Refused,
    basename as _basename,
    dirname as _dirname,
    normalize_folder_path as _normalize_folder_path,
    trash_key as _trash_key,
    trashed_records as _trashed_records,
)
from app.services.visibility import resolve_viewer
from app.services.personal_files import default_file_folder
from app.services.public_shares import revoke_file_links
from app.storage import StoredSizeMismatch, get_file_store
from openagents.core.onm_events import Event

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Files"])


# ---------------------------------------------------------------------------
# Permission model (v1.1): owner + visibility on every record.
#
#   owner       "human:<email>" (signed-in person) | "openagents:<agent>"
#               (identified agent) | the legacy `source` string for machines
#   visibility  "private" | "public" | NULL = inherit from channel_name.
#               Default: people and identified agents → private (in a thread:
#               inherit); legacy machine callers → public.
# ---------------------------------------------------------------------------

def _viewer_for(db, workspace, token, authorization, source=None):
    return resolve_viewer(db, workspace, token, authorization, agent_name=agent_name_from_source(source))


def _owner_for(viewer, source: Optional[str]) -> Optional[str]:
    if viewer.kind == "human" and viewer.email:
        return f"human:{viewer.email}"
    if viewer.kind == "agent":
        return f"openagents:{viewer.agent_name}"
    src = (source or "").strip()
    return src or None


def _visibility_for(viewer, channel_name: Optional[str], requested: Optional[str]) -> Optional[str]:
    if requested == "inherit" and channel_name:
        return None
    v = normalize_visibility(requested)
    if v in ("private", "public"):
        return v
    if viewer.machine:
        return "public"
    return None if channel_name else "private"


def _access_meta(db, workspace_id, viewer, record: FileRecord) -> dict:
    return resource_meta(db, str(workspace_id), viewer, resource_for_file(record))


def _visible(db, workspace_id, viewer, records):
    return records if viewer.machine else filter_files(db, str(workspace_id), viewer, records)


def _rights(db, workspace, viewer) -> tuple:
    """(may_read, may_act) on a file record for the caller: the rights reading
    and deleting one file take, which files_write applies to every record a
    change touches (as it does for the bots' tools)."""
    wid = str(workspace.id)
    return (lambda r: can_read_file(db, wid, viewer, r),
            lambda r: allowed(db, viewer, resource_for_file(r), "act", wid))

# Content types safe to render inline in the workspace origin. Raster images
# only — NOT image/svg+xml (scriptable) and NOT text/html.
INLINE_SAFE_CONTENT_TYPES = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/x-icon",
}


def _organize_filename(db: Session, workspace_id, filename: str, folder: Optional[str] = None) -> str:
    """A bare name goes into `folder` (services/chat_files: the room's or the
    chat's folder for the day) under its own name, "(2)" when taken; a name
    with a folder in it stays where it says."""
    if "/" in filename:
        return filename
    from app.services.chat_files import free_path
    name = files_write.sanitize_upload_name(filename) or "file"
    return free_path(db, workspace_id, folder or "uploaded_files", name)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class Base64UploadRequest(BaseModel):
    """JSON upload request (for agents)."""
    filename: str
    content_base64: str
    content_type: Optional[str] = "application/octet-stream"
    channel_name: Optional[str] = None
    dm_with: Optional[str] = None       # a one-to-one chat's other side: its folder
    network: str
    source: Optional[str] = "human:user"
    post_to_channel: bool = False       # also post a chat message with the file attached
    caption: Optional[str] = None       # message text when post_to_channel is set
    visibility: Optional[str] = None    # private | public | None = default


class FromUrlUploadRequest(BaseModel):
    """Download a file from a URL into workspace storage (for agents).

    Lets agents persist an image found via /v1/search/images (or any direct
    file URL) and, with post_to_channel, share it in the chat as an inline
    attachment in one call.
    """
    url: str
    network: str
    filename: Optional[str] = None
    visibility: Optional[str] = None    # private | public | None = default
    channel_name: Optional[str] = None
    dm_with: Optional[str] = None       # a one-to-one chat's other side: its folder
    source: Optional[str] = "human:user"
    post_to_channel: bool = False
    caption: Optional[str] = None


class FolderCreateRequest(BaseModel):
    """Create an (empty) folder."""
    network: str
    path: str
    source: Optional[str] = "human:user"


class FolderRenameRequest(BaseModel):
    """Rename or move a folder and everything under it."""
    network: str
    path: str
    new_path: str
    source: Optional[str] = "human:user"


# ---------------------------------------------------------------------------
# Folders
#
# Folders are purely logical: there is no folder table, only the path prefix in
# `FileRecord.filename`. An empty folder is kept alive by a zero-byte `.keep`
# record, the same convention the UI used to write by hand. The changes
# themselves are in services/files_write.py, which the bots' tools share.
# ---------------------------------------------------------------------------

def _refused(r: Refused):
    return json_response(ResponseCode(r.status), r.message, data=r.data)


@router.post("/files/folders")
async def create_folder(
    request: FolderCreateRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Create an empty folder, materialised as a zero-byte `.keep` record."""
    path = _normalize_folder_path(request.path)
    if not path:
        return json_response(ResponseCode.BAD_REQUEST, "Invalid folder path")

    workspace = _resolve_workspace(db, request.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization, request.source)
    try:
        event = files_write.make_folder(db, str(workspace.id), path, source=request.source or "human:user",
                                        owner=_owner_for(_viewer, request.source))
    except Refused as r:
        return _refused(r)

    # Keep the folder even when its separate change record is refused.
    db.commit()

    record_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash)

    return success_response({"path": path})


@router.patch("/files/folders")
async def rename_folder(
    request: FolderRenameRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Rename or move a folder by rewriting the path prefix of its contents."""
    path = _normalize_folder_path(request.path)
    new_path = _normalize_folder_path(request.new_path)
    if not path or not new_path:
        return json_response(ResponseCode.BAD_REQUEST, "Invalid folder path")
    if path == new_path:
        return success_response({"path": new_path, "updated": 0})
    # Moving a folder inside itself would orphan every record under it
    if new_path.startswith(f"{path}/"):
        return json_response(ResponseCode.BAD_REQUEST, "Cannot move a folder into itself")

    workspace = _resolve_workspace(db, request.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    may_read, may_act = _rights(db, workspace, _viewer_for(db, workspace, x_workspace_token, authorization,
                                                           request.source))
    try:
        count, event = files_write.rename_folder(db, str(workspace.id), path, new_path,
                                                 source=request.source or "human:user",
                                                 may_read=may_read, may_act=may_act)
    except Refused as r:
        return _refused(r)

    # Save the prefix rewrite before attempting its separate change record.
    db.commit()

    record_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash)

    return success_response({"path": new_path, "updated": count})


@router.delete("/files/folders")
async def delete_folder(
    network: str = Query(..., description="Network (workspace) ID or slug"),
    path: str = Query(..., description="Folder path to delete"),
    source: Optional[str] = Query("human:user"),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Soft-delete a folder and everything inside it."""
    folder = _normalize_folder_path(path)
    if not folder:
        return json_response(ResponseCode.BAD_REQUEST, "Invalid folder path")

    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    may_read, may_act = _rights(db, workspace, _viewer_for(db, workspace, x_workspace_token, authorization, source))
    try:
        records = files_write.existing_folder(db, str(workspace.id), folder, may_read=may_read, may_act=may_act)
    except Refused as r:
        return _refused(r)

    for record in records:
        record.status = "deleted"
    revoke_file_links(db, [r.id for r in records])

    # Save the soft-delete before attempting its separate change record.
    db.commit()

    record_file_change(
        db,
        workspace,
        FileChange(
            type=FileChangeKind.FOLDER_DELETED,
            source=source or "human:user",
            target="core",
            payload={"path": folder, "count": len(records)},
        ),
        token=x_workspace_token or workspace.password_hash,
    )

    return success_response({"path": folder, "deleted": len(records)})


# ---------------------------------------------------------------------------
# POST /v1/files — upload (multipart or base64 JSON)
# ---------------------------------------------------------------------------

@router.post("/files")
async def upload_file(
    # Multipart fields
    file: Optional[UploadFile] = File(None),
    network: Optional[str] = Form(None),
    channel_name: Optional[str] = Form(None),
    source: Optional[str] = Form(None),
    visibility: Optional[str] = Form(None),
    # A one-to-one chat's file: the other side, so it goes into that chat's folder.
    dm_with: Optional[str] = Form(None),
    # Auth headers
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """
    Upload a file to the workspace shared storage.

    Accepts multipart/form-data (UI uploads) or JSON body (agent uploads).
    """
    # Determine if this is multipart or we need to parse JSON from body
    if file and file.filename and network:
        # Multipart upload
        data = await file.read()
        content_type = file.content_type or "application/octet-stream"
        filename = file.filename
        uploaded_by = source or "human:user"
        network_id = network
    else:
        return json_response(ResponseCode.BAD_REQUEST, "Missing required fields: file and network")

    # Validate size
    if len(data) > config.MAX_FILE_SIZE:
        return json_response(
            ResponseCode.BAD_REQUEST,
            f"File too large. Maximum size: {config.MAX_FILE_SIZE // (1024*1024)}MB",
        )

    # Resolve workspace
    workspace = _resolve_workspace(db, network_id)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization, source)
    from app.services import virtual_rooms
    virtual = virtual_rooms.upload_room(workspace.id, channel_name, _viewer.agent_name)
    if virtual:
        channel_name = None
        uploaded_by = f"openagents:{virtual.bot}"
        dm_with = f"human:{virtual.owner}"
    filename = _organize_filename(db, workspace.id, filename, default_file_folder(db, workspace.id, _viewer, channel_name, dm_with))
    # Save to storage backend (use basename for physical storage, full path for DB)
    file_id = str(uuid.uuid4())
    store = get_file_store()
    storage_name = filename.rsplit("/", 1)[-1] if "/" in filename else filename
    loop = asyncio.get_event_loop()
    try:
        storage_key = await loop.run_in_executor(
            None, store.save, str(workspace.id), file_id, storage_name, data,
        )
    except ValueError as exc:
        return json_response(ResponseCode.BAD_REQUEST, str(exc))

    # Insert DB record
    record = FileRecord(
        id=file_id,
        workspace_id=str(workspace.id),
        filename=filename,
        content_type=content_type,
        size=len(data),
        storage_key=storage_key,
        uploaded_by=uploaded_by,
        channel_name=channel_name,
        owner=_owner_for(_viewer, uploaded_by),
        visibility="private" if virtual else _visibility_for(_viewer, channel_name, visibility),
    )
    db.add(record)

    # Emit event
    event = FileChange(
        type=FileChangeKind.UPLOADED,
        source=uploaded_by,
        target=f"channel/{channel_name}" if channel_name else "core",
        payload={
            "file_id": file_id,
            "filename": filename,
            "content_type": content_type,
            "size": len(data),
        },
    )
    if virtual:
        await virtual_rooms.commit_upload(db, workspace.id, virtual, store, storage_key)
    elif stage_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash):
        db.commit()

    return success_response({
        "id": file_id,
        "filename": filename,
        "content_type": content_type,
        "size": len(data),
        "uploaded_by": uploaded_by,
        "channel_name": channel_name,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        **_access_meta(db, workspace.id, _viewer, record),
    })


async def _post_attachment_message(
    db: Session,
    workspace: Workspace,
    record: FileRecord,
    caption: Optional[str],
    token: Optional[str],
    *,
    virtual=None,
) -> bool:
    """Post a chat message carrying the file as an inline attachment.

    Same payload shape as the cloud image agents (services/cloud_agent.py),
    which the frontend already renders inline. Returns False when the file
    has no channel to post into.
    """
    if not record.channel_name and virtual is None:
        return False
    event = Event(
        type="workspace.message.posted",
        source=record.uploaded_by,
        target=virtual.target if virtual else f"channel/{record.channel_name}",
        payload={
            "content": caption or record.filename.rsplit("/", 1)[-1],
            "message_type": "chat",
            "attachments": [{
                "file_id": record.id,
                "filename": record.filename,
                "content_type": record.content_type,
                "size": record.size,
            }],
        },
    )
    if virtual:
        from app.services.push import fanout_for_event
        from app.services.virtual_replies import deliver

        _, dm = await deliver(db, workspace, event)
        if dm:
            await asyncio.to_thread(fanout_for_event, str(workspace.id), dm)
    elif await try_stage_message(event, workspace, db, token=token or workspace.password_hash) is not None:
        db.commit()
    return True


# ---------------------------------------------------------------------------
# POST /v1/files/base64 — JSON base64 upload (for agents)
# ---------------------------------------------------------------------------

@router.post("/files/base64")
async def upload_file_base64(
    body: Base64UploadRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Upload a file via JSON with base64-encoded content (for agent uploads)."""
    try:
        data = base64.b64decode(body.content_base64)
    except Exception:
        return json_response(ResponseCode.BAD_REQUEST, "Invalid base64 content")

    if len(data) > config.MAX_FILE_SIZE:
        return json_response(
            ResponseCode.BAD_REQUEST,
            f"File too large. Maximum size: {config.MAX_FILE_SIZE // (1024*1024)}MB",
        )

    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
    from app.services import virtual_rooms
    virtual = virtual_rooms.upload_room(workspace.id, body.channel_name, _viewer.agent_name)
    channel_name = None if virtual else body.channel_name
    source = f"openagents:{virtual.bot}" if virtual else body.source or "human:user"
    dm_with = f"human:{virtual.owner}" if virtual else body.dm_with
    organized_filename = _organize_filename(db, workspace.id, body.filename, default_file_folder(db, workspace.id, _viewer, channel_name, dm_with))

    file_id = str(uuid.uuid4())
    store = get_file_store()
    storage_name = organized_filename.rsplit("/", 1)[-1] if "/" in organized_filename else organized_filename
    loop = asyncio.get_event_loop()
    try:
        storage_key = await loop.run_in_executor(
            None, store.save, str(workspace.id), file_id, storage_name, data,
        )
    except ValueError as exc:
        return json_response(ResponseCode.BAD_REQUEST, str(exc))

    record = FileRecord(
        id=file_id,
        workspace_id=str(workspace.id),
        filename=organized_filename,
        content_type=body.content_type,
        size=len(data),
        storage_key=storage_key,
        uploaded_by=source,
        channel_name=channel_name,
        owner=_owner_for(_viewer, body.source),
        visibility="private" if virtual else _visibility_for(_viewer, channel_name, body.visibility),
    )
    db.add(record)

    event = FileChange(
        type=FileChangeKind.UPLOADED,
        source=source,
        target=f"channel/{channel_name}" if channel_name else "core",
        payload={
            "file_id": file_id,
            "filename": organized_filename,
            "content_type": body.content_type,
            "size": len(data),
        },
    )
    if virtual:
        await virtual_rooms.commit_upload(db, workspace.id, virtual, store, storage_key)
    elif stage_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash):
        db.commit()

    posted = False
    if body.post_to_channel:
        posted = await _post_attachment_message(db, workspace, record, body.caption, x_workspace_token, virtual=virtual)

    return success_response({
        "id": file_id,
        "filename": organized_filename,
        "content_type": body.content_type,
        "size": len(data),
        "uploaded_by": source,
        "channel_name": channel_name,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "posted_to_channel": posted,
        **_access_meta(db, workspace.id, _viewer, record),
    })


# ---------------------------------------------------------------------------
# POST /v1/files/from_url — download a URL into workspace storage (for agents)
# ---------------------------------------------------------------------------

# Shared with /v1/fetch (and files_write.fetch_url, which sends it) — see
# OUTBOUND_USER_AGENT for why they must match.
_DOWNLOAD_UA = OUTBOUND_USER_AGENT


@router.post("/files/from_url")
async def upload_file_from_url(
    body: FromUrlUploadRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Download a file (typically an image search result) into workspace
    storage; with post_to_channel it is also shared in the chat as an
    inline attachment."""
    workspace = _resolve_workspace(db, body.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
    from app.services import virtual_rooms
    virtual = virtual_rooms.upload_room(workspace.id, body.channel_name, _viewer.agent_name)
    channel_name = None if virtual else body.channel_name
    source = f"openagents:{virtual.bot}" if virtual else body.source or "human:user"

    try:
        data, content_type, url_name = await files_write.fetch_url(body.url)
    except Refused as r:
        return _refused(r)

    filename = body.filename or url_name
    dm_with = f"human:{virtual.owner}" if virtual else body.dm_with
    organized_filename = _organize_filename(db, workspace.id, filename, default_file_folder(db, workspace.id, _viewer, channel_name, dm_with))

    file_id = str(uuid.uuid4())
    store = get_file_store()
    storage_name = organized_filename.rsplit("/", 1)[-1] if "/" in organized_filename else organized_filename
    loop = asyncio.get_event_loop()
    try:
        storage_key = await loop.run_in_executor(
            None, store.save, str(workspace.id), file_id, storage_name, data,
        )
    except ValueError as exc:
        return json_response(ResponseCode.BAD_REQUEST, str(exc))

    record = FileRecord(
        id=file_id,
        workspace_id=str(workspace.id),
        filename=organized_filename,
        content_type=content_type,
        size=len(data),
        storage_key=storage_key,
        uploaded_by=source,
        channel_name=channel_name,
        owner=_owner_for(_viewer, body.source),
        visibility="private" if virtual else _visibility_for(_viewer, channel_name, body.visibility),
    )
    db.add(record)

    event = FileChange(
        type=FileChangeKind.UPLOADED,
        source=source,
        target=f"channel/{channel_name}" if channel_name else "core",
        payload={
            "file_id": file_id,
            "filename": organized_filename,
            "content_type": content_type,
            "size": len(data),
            "source_url": body.url,
        },
    )
    if virtual:
        await virtual_rooms.commit_upload(db, workspace.id, virtual, store, storage_key)
    elif stage_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash):
        db.commit()

    posted = False
    if body.post_to_channel:
        posted = await _post_attachment_message(db, workspace, record, body.caption, x_workspace_token, virtual=virtual)

    return success_response({
        "id": file_id,
        "filename": organized_filename,
        "content_type": content_type,
        "size": len(data),
        "uploaded_by": source,
        "channel_name": channel_name,
        "source_url": body.url,
        "posted_to_channel": posted,
        **_access_meta(db, workspace.id, _viewer, record),
    })


# ---------------------------------------------------------------------------
# POST /v1/files/upload — upload into a folder, keeping the name
#
# `POST /files` was written for agents dropping a file into the workspace: a
# bare name is rewritten to uploaded_files/<timestamp>_<name> so nothing ever
# collides and everything lands in one bucket. A file browser needs the
# opposite — the file goes where the user is standing, under the name they
# recognise — so this is a separate endpoint rather than a flag on that one,
# and the old behaviour stays exactly as agents rely on it.
# ---------------------------------------------------------------------------

@router.post("/files/upload")
async def upload_files_to_folder(
    files: list[UploadFile] = File(..., description="One or more files"),
    network: str = Form(...),
    path: str = Form("", description="Destination folder; empty is the root"),
    source: Optional[str] = Form(None),
    channel_name: Optional[str] = Form(None),
    visibility: Optional[str] = Form(None),
    on_conflict: str = Form("rename", description="rename | replace | error"),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """
    Upload one or more files into a folder, under their own names.

    Every file is handled on its own: one that's too large or badly named is
    reported in `skipped` while the rest still land, because failing a whole
    drag-and-drop over one bad file in it is worse than a partial result the
    client can show.

    `on_conflict` decides what an existing name means — `rename` picks the next
    free "(2)" name, `replace` soft-deletes the old record, `error` skips the
    file and says so.
    """
    if on_conflict not in CONFLICT_MODES:
        return json_response(
            ResponseCode.BAD_REQUEST, f"on_conflict must be one of: {', '.join(CONFLICT_MODES)}"
        )

    folder = _normalize_folder_path(path) if path else None
    if path and folder is None:
        return json_response(ResponseCode.BAD_REQUEST, "Invalid path")

    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    if not files:
        return json_response(ResponseCode.BAD_REQUEST, "No files in the request")

    uploaded_by = source or "human:user"
    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization, source)
    _owner = _owner_for(_viewer, uploaded_by)
    _vis = _visibility_for(_viewer, channel_name, visibility)
    may_read, may_act = _rights(db, workspace, _viewer)
    store = get_file_store()
    loop = asyncio.get_event_loop()

    # Names already in use, plus the ones this request hands out — two files
    # named report.pdf in one drop must not both become report.pdf.
    taken = files_write.active_names(db, str(workspace.id))

    uploaded: list[dict] = []
    skipped: list[dict] = []
    pending_events: list[FileChange] = []

    for upload in files:
        name = files_write.sanitize_upload_name(upload.filename or "")
        if not name:
            skipped.append({"filename": upload.filename, "reason": "invalid_name"})
            continue

        data = await upload.read()
        if len(data) > config.MAX_FILE_SIZE:
            skipped.append({
                "filename": name,
                "reason": "too_large",
                "detail": f"Maximum size: {config.MAX_FILE_SIZE // (1024 * 1024)}MB",
            })
            continue

        try:
            target, replaced_ids = files_write.upload_target(db, str(workspace.id), folder, name, on_conflict, taken,
                                                             may_read=may_read, may_act=may_act)
        except Refused as r:
            # `replace` over a file the caller may not change is that file's
            # owner's to decide; the rest of the drop still lands.
            skipped.append({"filename": name, "reason": "no_access" if r.status == 403 else "exists"})
            continue
        replaced = bool(replaced_ids)

        content_type = upload.content_type or "application/octet-stream"
        file_id = str(uuid.uuid4())
        try:
            storage_key = await loop.run_in_executor(
                None, store.save, str(workspace.id), file_id, _basename(target), data,
            )
        except ValueError as exc:
            skipped.append({"filename": name, "reason": "storage_error", "detail": str(exc)})
            continue

        # Same event as POST /files — existing listeners shouldn't have to
        # learn about a second upload route. They're emitted after the commit
        # below: a rejected event must not cost the user their upload.
        record, event = files_write.add_file(
            db, str(workspace.id), file_id, target, data, content_type, storage_key,
            uploaded_by=uploaded_by, owner=_owner, visibility=_vis, channel_name=channel_name,
            replaced_ids=replaced_ids,
        )
        taken.add(target)
        pending_events.append(event)

        kind = kind_for(target, content_type)
        payload = _file_payload(record, _basename(target), kind, KIND_GROUPS[kind],
                                _access_meta(db, workspace.id, _viewer, record))
        payload["replaced"] = replaced
        payload["renamed_from"] = name if _basename(target) != name else None
        uploaded.append(payload)

    db.commit()

    for event in pending_events:
        record_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash)

    return success_response({
        "path": folder or "",
        "files": uploaded,
        "skipped": skipped,
        "uploaded_count": len(uploaded),
        "skipped_count": len(skipped),
    })


# ---------------------------------------------------------------------------
# Trash
#
# Deleting has always been soft — status flips to "deleted" and the bytes stay
# — but nothing recorded *when*, or that ten records went away as one folder,
# so a deleted thing could be neither shown nor brought back. These endpoints
# add that layer without touching the existing DELETE routes:
#
#   POST /files/trash          move files/folders to the trash
#   GET  /files/trash          list what's in it
#   POST /files/trash/restore  put entries back
#   POST /files/trash/purge    delete entries for real, bytes included
#
# Purging is the only thing here that destroys anything.
#
# Records deleted by the older DELETE routes have no trash metadata; the
# listing treats each as its own single-file entry, so nothing is stranded.
#
# All of these must be declared before /files/{file_id}.
# ---------------------------------------------------------------------------

class TrashRequest(BaseModel):
    """Move files and/or folders to the trash."""
    network: str
    file_ids: Optional[list[str]] = None
    paths: Optional[list[str]] = None
    source: Optional[str] = "human:user"


class TrashActionRequest(BaseModel):
    """Restore or purge trash entries — by id, or the lot."""
    network: str
    trash_ids: Optional[list[str]] = None
    all: bool = False
    source: Optional[str] = "human:user"


_trash_entries = files_write.trash_entries


@router.post("/files/trash")
async def move_to_trash(
    request: TrashRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """
    Move files and folders to the trash.

    Each folder becomes one entry however many files it holds, so restoring is
    the same gesture as deleting was. Anything already gone is reported in
    `not_found` rather than failing the request — a stale list on the client
    shouldn't block deleting the rest.
    """
    if not request.file_ids and not request.paths:
        return json_response(ResponseCode.BAD_REQUEST, "Nothing to delete: pass file_ids or paths")

    workspace = _resolve_workspace(db, request.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    may_read, may_act = _rights(db, workspace, _viewer_for(db, workspace, x_workspace_token, authorization,
                                                           request.source))
    try:
        entries, not_found, pending_events = files_write.trash(
            db, str(workspace.id), file_ids=request.file_ids or [], paths=request.paths or [],
            source=request.source or "human:user", may_read=may_read, may_act=may_act)
    except Refused as r:
        return _refused(r)

    db.commit()

    for event in pending_events:
        record_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash)

    return success_response({
        "entries": entries,
        "not_found": not_found,
        "trashed_count": sum(e["file_count"] for e in entries),
    })


@router.get("/files/trash")
def list_trash(
    network: str = Query(..., description="Network (workspace) ID or slug"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """
    What's in the trash, newest first.

    One entry per delete action: a deleted folder is a single row holding its
    files, not N loose ones. `files` previews the first few; `file_count` is
    the real number. Empty-folder `.keep` placeholders never count.
    """
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    entries = _trash_entries(_visible(db, workspace.id, _viewer, _trashed_records(db, str(workspace.id))))
    page = entries[offset:offset + limit]

    return success_response({
        "entries": page,
        "total": len(entries),
        "file_total": sum(e["file_count"] for e in entries),
        "size_total": sum(e["size"] for e in entries),
        "limit": limit,
        "offset": offset,
    })


@router.post("/files/trash/restore")
async def restore_from_trash(
    request: TrashActionRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """
    Put trash entries back where they were.

    If something has taken the name in the meantime, the restored file lands
    beside it as "report (2).pdf" rather than overwriting or failing — the
    trash's job is to give things back, not to adjudicate names.
    """
    workspace = _resolve_workspace(db, request.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    if not request.all and not request.trash_ids:
        return json_response(ResponseCode.BAD_REQUEST, "Pass trash_ids or all=true")

    may_read, may_act = _rights(db, workspace, _viewer_for(db, workspace, x_workspace_token, authorization,
                                                           request.source))
    try:
        entries, not_found, events = files_write.restore(
            db, str(workspace.id), trash_ids=None if request.all else (request.trash_ids or []),
            source=request.source or "human:user", may_read=may_read, may_act=may_act)
    except Refused as r:
        return _refused(r)
    if not entries:
        return success_response({"entries": [], "restored_count": 0, "not_found": not_found})

    db.commit()

    for event in events:
        record_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash)

    return success_response({
        "entries": entries,
        "restored_count": sum(e["file_count"] for e in entries),
        "not_found": not_found,
    })


@router.post("/files/trash/purge")
async def purge_trash(
    request: TrashActionRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """
    Delete trash entries for real — records and stored bytes, unrecoverable.

    `all=true` is the "empty trash" button. Storage failures don't stop the
    sweep: a missing object is exactly what we were trying to achieve, and a
    record left pointing at bytes that can't be removed is worse than an
    orphaned object.
    """
    workspace = _resolve_workspace(db, request.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    if not request.all and not request.trash_ids:
        return json_response(ResponseCode.BAD_REQUEST, "Pass trash_ids or all=true")

    # `all` is everything in the trash the caller may see, as the list shows it.
    may_read, may_act = _rights(db, workspace, _viewer_for(db, workspace, x_workspace_token, authorization,
                                                           request.source))
    try:
        grouped, not_found = files_write.trash_selection(
            db, str(workspace.id), None if request.all else (request.trash_ids or []),
            may_read=may_read, may_act=may_act)
    except Refused as r:
        return _refused(r)
    records = [r for group in grouped.values() for r in group]

    store = get_file_store()
    loop = asyncio.get_event_loop()
    purged_ids = set()
    storage_errors = 0

    for record in records:
        try:
            await loop.run_in_executor(None, store.delete, record.storage_key)
        except Exception:  # noqa: BLE001 — see docstring
            storage_errors += 1
            logger.warning("Trash purge: could not delete %s", record.storage_key, exc_info=True)
        purged_ids.add(_trash_key(record))
        db.delete(record)

    db.commit()

    if records:
        record_file_change(
            db,
            workspace,
            FileChange(
                type=FileChangeKind.TRASH_PURGED,
                source=request.source or "human:user",
                target="core",
                payload={"count": len(records)},
            ),
            token=x_workspace_token or workspace.password_hash,
        )

    return success_response({
        "purged_count": len(records),
        "entry_count": len(purged_ids),
        "storage_errors": storage_errors,
        "not_found": not_found,
    })


# ---------------------------------------------------------------------------
# GET /v1/files — list files
# ---------------------------------------------------------------------------

@router.get("/files")
def list_files(
    network: str = Query(..., description="Network (workspace) ID or slug"),
    status: str = Query("active", description="Filter by status"),
    channel_name: Optional[str] = Query(None, description="Filter by channel name"),
    uploaded_by: Optional[str] = Query(None, description="Filter by uploader (e.g. openagents:agent-name)"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """List files in a workspace."""
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    query = (
        select(FileRecord)
        .where(FileRecord.workspace_id == str(workspace.id))
        .where(FileRecord.status == status)
    )
    if channel_name:
        query = query.where(FileRecord.channel_name == channel_name)
    if uploaded_by:
        query = query.where(FileRecord.uploaded_by == uploaded_by)
    query = query.order_by(FileRecord.created_at.desc())

    # Permission model: a person / identified agent sees owner ∪ grants ∪
    # public ∪ files inheriting from a thread they can read. Machines see all.
    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    query = query.where(file_read_clause(db, workspace.id, _viewer))
    total = db.execute(select(func.count()).select_from(query.order_by(None).subquery())).scalar()
    rows = db.execute(query.offset(offset).limit(limit)).scalars().all()
    metadata = file_metadata_many(db, workspace.id, _viewer, rows)

    return success_response({
        "files": [
            {
                "id": f.id,
                "filename": f.filename,
                "content_type": f.content_type,
                "size": f.size,
                "uploaded_by": f.uploaded_by,
                "channel_name": f.channel_name,
                "status": f.status,
                "created_at": f.created_at.isoformat() if f.created_at else None,
                **metadata[f.id],
            }
            for f in rows
        ],
        "total": total,
        # Aggregate bytes across the workspace, including private files and
        # recoverable trash. Never derive storage from a viewer-filtered page.
        **({"storage": _workspace_storage_usage(db, str(workspace.id))} if offset == 0 else {}),
    })


def _workspace_storage_usage(db: Session, workspace_id: str) -> dict:
    active, trash = db.execute(
        select(
            func.coalesce(func.sum(case((FileRecord.status == "active", FileRecord.size), else_=0)), 0),
            func.coalesce(func.sum(case((FileRecord.status == "deleted", FileRecord.size), else_=0)), 0),
        ).where(FileRecord.workspace_id == workspace_id)
    ).one()
    return {
        "used_bytes": int(active + trash),
        "active_bytes": int(active),
        "trash_bytes": int(trash),
        # There is currently no workspace quota in the storage configuration.
        # Only report a capacity here when the backend implements one.
        "limit_bytes": None,
    }


# ---------------------------------------------------------------------------
# Browsing
#
# `GET /files` hands back one flat page of records and leaves the caller to
# rebuild the folder tree from filename prefixes. That works until the page
# limit cuts in: the client then derives its folders, counts and type filters
# from an arbitrary slice of the workspace and has no way to know it.
#
# `GET /files/browse` does that derivation server-side, over every record in
# scope: one folder's worth of subfolders and files, so a client can open the
# root and walk down a level at a time instead of loading the whole workspace
# to draw a tree.
#
# It must be declared before /files/{file_id}, or FastAPI matches "browse" as
# a file ID.
# ---------------------------------------------------------------------------

def _file_payload(record: FileRecord, relative: str, kind: str, group: str, meta: Optional[dict] = None) -> dict:
    return {
        **(meta or {}),
        "id": record.id,
        "filename": record.filename,
        "relative_name": relative,
        "name": _basename(relative),
        "content_type": record.content_type,
        "size": record.size,
        "uploaded_by": record.uploaded_by,
        "channel_name": record.channel_name,
        "status": record.status,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "kind": kind,
        "type_group": group,
    }


@router.get("/files/browse")
def browse_files(
    network: str = Query(..., description="Network (workspace) ID or slug"),
    path: str = Query("", description="Folder to browse; empty is the root"),
    recursive: bool = Query(
        False, description="False lists this level only; true flattens the whole subtree"
    ),
    include: str = Query("both", description="both | files | folders"),
    q: Optional[str] = Query(None, description="Filter entries by name, case-insensitive"),
    type_group: Optional[str] = Query(
        None, alias="type", description=f"Filter files by group: {', '.join(FILTER_GROUPS)}"
    ),
    sort: str = Query("name", description="name | recent | size"),
    order: Optional[str] = Query(None, description="asc | desc; defaults per sort key"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """
    What's inside one folder: its subfolders and its files.

    Default (`recursive=false`) is one level, the way a file browser opens a
    directory — the root call gives a client every top-level folder, and each
    expand is another call. `recursive=true` flattens the whole subtree
    instead, which is what a search or a "every image under here" filter wants.

    Counts are the point of the endpoint, so they're deliberate:

      per folder   `file_count` sits directly inside, `total_count` includes
                   its subtree, `folder_count` is how many subfolders it has —
                   enough to decide whether a node can be expanded
      `total`      files matching everything (path, q, type), before paging
      `scope_total` files matching path and q, before the type filter
      `type_counts` the same set broken down by type, so a filter menu can say
                   what picking each type would give you

    `.keep` placeholders keep empty folders alive and never count as files.
    Paging applies to files only; folders come back whole.
    """
    workspace = _resolve_workspace(db, network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    if include not in ("both", "files", "folders"):
        return json_response(ResponseCode.BAD_REQUEST, "include must be both, files or folders")
    if sort not in ("name", "recent", "size"):
        return json_response(ResponseCode.BAD_REQUEST, "sort must be name, recent or size")
    if order not in (None, "asc", "desc"):
        return json_response(ResponseCode.BAD_REQUEST, "order must be asc or desc")
    if type_group and type_group not in FILTER_GROUPS:
        return json_response(
            ResponseCode.BAD_REQUEST, f"type must be one of: {', '.join(FILTER_GROUPS)}"
        )

    folder = _normalize_folder_path(path) if path else None
    if path and folder is None:
        return json_response(ResponseCode.BAD_REQUEST, "Invalid path")

    query = (
        select(FileRecord)
        .where(FileRecord.workspace_id == str(workspace.id))
        .where(FileRecord.status == "active")
    )
    if folder:
        # autoescape: `startswith` compiles to LIKE, where `_` matches any
        # single character — and "uploaded_files/" is a real folder here.
        query = query.where(FileRecord.filename.startswith(f"{folder}/", autoescape=True))

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    records = db.execute(query.where(file_read_clause(db, workspace.id, _viewer))).scalars().all()

    # The subtree is fetched whole and walked here. Folder counts need every
    # descendant record anyway, and type classification can't be expressed in
    # SQL — the alternative, a `kind` column, would have to be backfilled and
    # kept in step with the frontend's mapping by hand.
    prefix = f"{folder}/" if folder else ""
    needle = q.lower() if q else None
    want_files = include in ("both", "files")
    want_folders = include in ("both", "folders")

    direct_counts: dict[str, int] = {}    # relative folder -> files sitting in it
    total_counts: dict[str, int] = {}     # relative folder -> files in its subtree
    child_folders: dict[str, set[str]] = {}
    type_counts: dict[str, int] = {}
    matched: list[tuple[FileRecord, str, str, str]] = []  # record, relative, kind, group

    for record in records:
        relative = record.filename[len(prefix):] if prefix else record.filename
        is_keep = _basename(relative) == KEEP_FILE
        rel_folder = _dirname(relative)

        if want_folders and rel_folder:
            segments = rel_folder.split("/")
            for i in range(len(segments)):
                ancestor = "/".join(segments[: i + 1])
                direct_counts.setdefault(ancestor, 0)
                total_counts.setdefault(ancestor, 0)
                child_folders.setdefault(ancestor, set())
                if i > 0:
                    child_folders["/".join(segments[:i])].add(ancestor)
                if not is_keep:
                    total_counts[ancestor] += 1
            if not is_keep:
                direct_counts[rel_folder] += 1

        if not want_files or is_keep:
            continue
        if not recursive and rel_folder:
            continue
        if needle and needle not in relative.lower():
            continue

        kind = kind_for(record.filename, record.content_type)
        group = KIND_GROUPS[kind]
        type_counts[group] = type_counts.get(group, 0) + 1

        if type_group and group != type_group:
            continue
        matched.append((record, relative, kind, group))

    descending = (order == "desc") if order else sort in ("recent", "size")
    if sort == "size":
        matched.sort(key=lambda m: m[0].size or 0, reverse=descending)
    elif sort == "recent":
        matched.sort(
            key=lambda m: m[0].created_at.timestamp() if m[0].created_at else 0.0,
            reverse=descending,
        )
    else:
        matched.sort(key=lambda m: m[1].lower(), reverse=descending)

    page = matched[offset:offset + limit]
    metadata = file_metadata_many(db, workspace.id, _viewer, [entry[0] for entry in page])

    # Folders are matched by their own name, not by what's inside them: a
    # search for "report" should surface a folder called reports, not every
    # folder that happens to hold a report.
    folders = []
    for relative_path in sorted(direct_counts):
        if not recursive and "/" in relative_path:
            continue
        if needle and needle not in _basename(relative_path).lower():
            continue
        folders.append({
            "name": _basename(relative_path),
            "path": f"{folder}/{relative_path}" if folder else relative_path,
            "relative_path": relative_path,
            "depth": relative_path.count("/"),
            "file_count": direct_counts[relative_path],
            "folder_count": len(child_folders.get(relative_path, ())),
            "total_count": total_counts[relative_path],
        })

    return success_response({
        "path": folder or "",
        "recursive": recursive,
        "folders": folders,
        "folder_total": len(folders),
        "files": [_file_payload(*entry, metadata[entry[0].id]) for entry in page],
        "total": len(matched),
        "scope_total": sum(type_counts.values()),
        "type_counts": type_counts,
        "limit": limit,
        "offset": offset,
    })


# ---------------------------------------------------------------------------
# GET /v1/files/{file_id}/info — file metadata (no download)
# ---------------------------------------------------------------------------

class FileAccessPatch(BaseModel):
    """PATCH /v1/files/{id}: visibility 'private' | 'public' | 'inherit'
    (inherit = follow the thread; only for files attached to one)."""
    network: str
    visibility: Optional[str] = None


class FileMoveRequest(BaseModel):
    network: str
    path: str                       # the whole new path: "folder/sub/name.pdf", or "name.pdf" at the top
    source: Optional[str] = "human:user"


@router.post("/files/{file_id}/move")
async def move_file(
    file_id: str,
    body: FileMoveRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Rename one file or move it to another folder (Pixel Team #75).

    The same change the bots' workspace_move_file makes (files_write.move_file):
    the `act` right on the file, a folder that exists (found whatever its
    letter case), and a name nobody else has (409). A viewer cannot.
    """
    record = db.execute(select(FileRecord).where(FileRecord.id == file_id)).scalar_one_or_none()
    if not record or record.status != "active" or _basename(record.filename) == KEEP_FILE:
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    workspace = _resolve_workspace(db, body.network)
    if not workspace or str(workspace.id) != str(record.workspace_id):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")
    wid = str(workspace.id)
    viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
    may_read, may_act = _rights(db, workspace, viewer)
    if not may_read(record):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    from app.access import verify_workspace_access
    if not verify_workspace_access(workspace, x_workspace_token, authorization, db, min_role="member"):
        return json_response(ResponseCode.FORBIDDEN, "Only workspace members can move files")

    raw = (body.path or "").strip().lstrip("/")
    folder_part, _, name = raw.rpartition("/")
    try:
        if not name:
            raise Refused(400, "Invalid file name")
        folder = ""
        if folder_part:
            folder = files_write.folder_named(db, wid, folder_part)
            if not folder:
                raise Refused(404, f'Folder "{folder_part}" not found')
        target = f"{folder}/{name}" if folder else name
        # A file named like a folder beside it would hide one of them.
        if files_write.folder_named(db, wid, target):
            raise Refused(409, f'"{target}" already exists')
        before = record.filename
        event = files_write.move_file(db, wid, record, target,
                                      source=body.source or "human:user", may_act=may_act)
    except Refused as r:
        db.rollback()
        return _refused(r)
    if event is not None:
        db.commit()
        record_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash)
    return success_response({
        "id": record.id,
        "filename": record.filename,
        "previous_filename": before,
        "content_type": record.content_type,
        "size": record.size,
        **_access_meta(db, workspace.id, viewer, record),
    })


@router.patch("/files/{file_id}")
def update_file_access(
    file_id: str,
    body: FileAccessPatch,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Owner / admin (or a holder of the share right) changes a file's visibility."""
    record = db.execute(
        select(FileRecord).where(FileRecord.id == file_id)
    ).scalar_one_or_none()
    if not record or record.status != "active":
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    workspace = _resolve_workspace(db, body.network)
    if not workspace or str(workspace.id) != str(record.workspace_id):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")
    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    if not can_manage(db, _viewer, resource_for_file(record), str(workspace.id)):
        if not can_read_file(db, str(workspace.id), _viewer, record):
            return json_response(ResponseCode.NOT_FOUND, "File not found")
        return json_response(ResponseCode.FORBIDDEN, "Only the file's owner or an admin can change who sees it")
    if body.visibility is not None:
        raw = (body.visibility or "").strip().lower()
        if raw in ("inherit", "", "null"):
            if not record.channel_name:
                return json_response(ResponseCode.BAD_REQUEST, "Only files attached to a thread can inherit its visibility")
            record.visibility = None
        else:
            vis = normalize_visibility(raw)
            if vis not in ("private", "public"):
                return json_response(ResponseCode.BAD_REQUEST, "visibility must be 'private', 'public' or 'inherit'")
            record.visibility = vis
    db.commit()
    return success_response({
        "id": record.id,
        "filename": record.filename,
        "content_type": record.content_type,
        "size": record.size,
        "uploaded_by": record.uploaded_by,
        "channel_name": record.channel_name,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        **_access_meta(db, workspace.id, _viewer, record),
    })


# ---------------------------------------------------------------------------
# PUT /v1/files/{file_id}/content — save an edited markdown file
# ---------------------------------------------------------------------------

class FileContentPut(BaseModel):
    """PUT /v1/files/{id}/content: the whole new text. `base_sha256` is the
    hash of the bytes the editor opened; a mismatch means someone (often an
    agent) saved in between, and the save is refused rather than clobbering it."""
    network: str
    content: str
    base_sha256: Optional[str] = None
    source: Optional[str] = None


@router.put("/files/{file_id}/content")
async def update_file_content(
    file_id: str,
    body: FileContentPut,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Overwrite a markdown file's text in place. Markdown only, for now."""
    record = db.execute(
        select(FileRecord).where(FileRecord.id == file_id)
    ).scalar_one_or_none()
    if not record or record.status != "active":
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    workspace = _resolve_workspace(db, body.network)
    if not workspace or str(workspace.id) != str(record.workspace_id):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")
    # Editing takes `act`, same as editing a knowledge entry or deleting the file.
    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization, body.source)
    may_read, may_act = _rights(db, workspace, _viewer)
    if not may_read(record):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    if kind_for(record.filename, record.content_type) != "markdown":
        return json_response(ResponseCode.BAD_REQUEST, "Only markdown files can be edited")
    if not may_act(record):
        return json_response(ResponseCode.FORBIDDEN, "No permission to edit this file")

    data = body.content.encode("utf-8")
    if len(data) > config.MAX_FILE_SIZE:
        return json_response(
            ResponseCode.BAD_REQUEST,
            f"File too large. Maximum size: {config.MAX_FILE_SIZE // (1024*1024)}MB",
        )

    store = get_file_store()
    loop = asyncio.get_event_loop()
    if body.base_sha256:
        try:
            current = await loop.run_in_executor(None, store.read, record.storage_key)
        except FileNotFoundError:
            current = b""
        if hashlib.sha256(current).hexdigest() != body.base_sha256.strip().lower():
            return json_response(
                ResponseCode.CONFLICT,
                "This file changed since you opened it. Reload it to see the latest version.",
            )

    # Links and grants use the file ID. A fresh object key keeps an older
    # in-flight poster job from publishing stale bytes under the current key.
    old_key = record.storage_key
    try:
        storage_key = await loop.run_in_executor(
            None, store.save, str(workspace.id), file_id, f"revision-{uuid.uuid4().hex}", data,
        )
    except ValueError as exc:
        return json_response(ResponseCode.BAD_REQUEST, str(exc))

    async def discard(unreferenced):
        try:
            await loop.run_in_executor(None, store.delete, unreferenced)
        except Exception:
            logger.warning("Could not remove unreferenced object for file %s", file_id)

    try:
        changed = db.execute(update(FileRecord).where(
            FileRecord.id == file_id, FileRecord.storage_key == old_key,
            FileRecord.status == "active", FileRecord.filename == record.filename,
        ).values(storage_key=storage_key, size=len(data)))
    except Exception:
        db.rollback()
        await discard(storage_key)
        raise
    if not changed.rowcount:
        db.rollback()
        await discard(storage_key)
        return json_response(ResponseCode.CONFLICT, "This file changed. Reload it before saving.")
    db.commit()
    # Only remove the superseded object after the new reference is durable.
    # A storage cleanup failure does not turn a committed edit into a failed save.
    await discard(old_key)

    event = FileChange(
        type=FileChangeKind.UPDATED,
        source=_viewer.label,
        target=f"channel/{record.channel_name}" if record.channel_name else "core",
        payload={
            "file_id": record.id,
            "filename": record.filename,
            "content_type": record.content_type,
            "size": record.size,
        },
    )
    record_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash)

    return success_response({
        "id": record.id,
        "filename": record.filename,
        "content_type": record.content_type,
        "size": record.size,
        "uploaded_by": record.uploaded_by,
        "channel_name": record.channel_name,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "sha256": hashlib.sha256(data).hexdigest(),
        **_access_meta(db, workspace.id, _viewer, record),
    })


def _readable_active_file(file_id, x_workspace_token, authorization, db):
    record = db.execute(
        select(FileRecord).where(FileRecord.id == file_id)
    ).scalar_one_or_none()

    if not record or record.status != "active":
        return json_response(ResponseCode.NOT_FOUND, "File not found")

    workspace = _resolve_workspace(db, str(record.workspace_id))
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    if not can_read_file(db, str(workspace.id), _viewer, record):
        return json_response(ResponseCode.FORBIDDEN, "No access to this file")

    return record, workspace, _viewer


@router.get("/files/{file_id}/poster")
def file_poster(file_id: str, x_workspace_token: Optional[str] = Header(None),
                authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    from app.services.video_poster import PosterBusy, poster
    result = _readable_active_file(file_id, x_workspace_token, authorization, db)
    if isinstance(result, Response):
        return result
    record, workspace, viewer = result
    if not video_type(record.filename, record.content_type):
        return success_response({"image": None})
    key, size = record.storage_key, record.size
    # The file ACL uses the viewer. Slot ownership uses the verified credential:
    # a workspace or device token holder may choose its X-Agent-Name header.
    if viewer.is_human and viewer.email:
        requester = ("user", db.scalars(select(User.id).where(User.email == viewer.email)).one())
    elif x_workspace_token and x_workspace_token != workspace.password_hash and (node_id := db.scalar(
            select(Node.id).where(Node.workspace_id == workspace.id, Node.token == x_workspace_token,
                                  Node.scope_channel.is_(None)))):
        requester = ("node", node_id)
    else:
        requester = ("workspace", str(workspace.id))
    db.close()
    try:
        return success_response({"image": poster(get_file_store(), file_id, key, size, requester)})
    except PosterBusy:
        response = json_response(ResponseCode.TOO_MANY_REQUESTS, "Poster worker busy")
        response.headers["Retry-After"] = "1"
        return response


@router.get("/files/{file_id}/info")
def file_info(file_id: str, x_workspace_token: Optional[str] = Header(None),
              authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    result = _readable_active_file(file_id, x_workspace_token, authorization, db)
    if isinstance(result, Response):
        return result
    record, workspace, _viewer = result
    return success_response({
        "id": record.id,
        "filename": record.filename,
        "content_type": record.content_type,
        "size": record.size,
        "uploaded_by": record.uploaded_by,
        "channel_name": record.channel_name,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        **_access_meta(db, workspace.id, _viewer, record),
    })


# ---------------------------------------------------------------------------
# GET /v1/files/{file_id} — download
# ---------------------------------------------------------------------------

def _byte_span(value, size):
    # One range covers the native players' probes, normal reads, and seeks.
    # Unknown units and multipart ranges may be ignored (full response).
    if not value or not value.lower().startswith("bytes=") or "," in value:
        return None
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value, re.I)
    if not match or not any(match.groups()):
        return None
    left, right = match.groups()
    if left and right and int(right) < int(left):
        return None
    start = int(left) if left else max(0, size - int(right))
    end = min(int(right), size - 1) if left and right else size - 1
    if start > end:
        raise ValueError
    return start, end


class _FileStream(StreamingResponse):
    def __init__(self, body, length, **kwargs):
        self.body_handle = body

        def chunks():
            remaining = length
            while remaining:
                chunk = body.read(min(256 * 1024, remaining))
                if not chunk:
                    raise OSError("Stored file ended before its declared length")
                remaining -= len(chunk)
                yield chunk

        super().__init__(chunks(), **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.body_handle.close()


@router.get("/files/{file_id}")
def download_file(
    file_id: str,
    token: Optional[str] = Query(None),
    access_token: Optional[str] = Query(None, description="Bearer token for <img>/<a> (no headers there); identifies the signed-in person"),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    range_header: Optional[str] = Header(None, alias="Range"),
    if_range: Optional[str] = Header(None, alias="If-Range"),
    db: Session = Depends(get_db, scope="function"),
):
    """
    Download a file by ID.

    Trashed files stay readable. "deleted" means in the trash, not gone: the
    Trash view lists those records and draws a thumbnail for the images among
    them, which is what you decide a restore on. The bytes only disappear on
    purge, and purge deletes the record too — so a purged file 404s here on the
    record being missing, with no status check needed.
    """
    record = db.execute(
        select(FileRecord).where(FileRecord.id == file_id)
    ).scalar_one_or_none()

    if not record or record.status not in ("active", "deleted"):
        return json_response(ResponseCode.NOT_FOUND, "File not found")

    workspace = _resolve_workspace(db, str(record.workspace_id))
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    effective_token = x_workspace_token or token
    # Same as the event stream: a browser element cannot send headers, so the
    # signed-in person rides in the query.
    if not authorization and access_token:
        authorization = f"Bearer {access_token}"
    if not _verify_workspace_access(workspace, effective_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    _viewer = _viewer_for(db, workspace, effective_token, authorization)
    if not can_read_file(db, str(workspace.id), _viewer, record):
        return json_response(ResponseCode.FORBIDDEN, "No access to this file")

    # Only render a narrow allowlist of raster image types inline. SVG (which
    # can carry <script>) and HTML are served as downloads, not inline, so a
    # stored file can't execute script in the workspace origin (stored XSS).
    # Combined with X-Content-Type-Options: nosniff below, this closes the
    # inline-SVG / MIME-sniff XSS vector for agent-ingested files.
    ct = (record.content_type or "").split(";")[0].strip().lower()
    disposition = "inline" if ct in INLINE_SAFE_CONTENT_TYPES else "attachment"

    # RFC 6266 / RFC 5987: HTTP headers are Latin-1 only, so non-ASCII
    # filenames (e.g. "多媒体文件.txt") have to go through the
    # filename*=UTF-8''<percent-encoded> form with an ASCII fallback.
    # Without this, Starlette raises during header encoding and the
    # whole response becomes a 500.
    filename = record.filename or "file"
    ascii_fallback = filename.encode("ascii", "replace").decode("ascii").replace("?", "_")
    # Quotes and backslashes break the quoted-string in filename="..."
    ascii_fallback = ascii_fallback.replace("\\", "_").replace('"', "_")
    encoded = quote(filename, safe="")
    disposition_header = (
        f'{disposition}; filename="{ascii_fallback}"; '
        f"filename*=UTF-8''{encoded}"
    )

    headers = {"Content-Disposition": disposition_header, "X-Content-Type-Options": "nosniff",
               "Accept-Ranges": "bytes"}
    try:
        span = _byte_span(range_header if not if_range else None, record.size)
    except ValueError:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{record.size}"})
    store = get_file_store()
    try:
        video = video_type(filename, ct)
        if range_header or video:
            length = record.size
            if span:
                length = span[1] - span[0] + 1
                headers["Content-Range"] = f"bytes {span[0]}-{span[1]}/{record.size}"
            headers["Content-Length"] = str(length)
            return _FileStream(store.open_stream(record.storage_key, span, record.size), length,
                               status_code=206 if span else 200, media_type=video or record.content_type, headers=headers)
        return Response(content=store.read(record.storage_key), media_type=record.content_type, headers=headers)
    except StoredSizeMismatch:
        return json_response(ResponseCode.INTERNAL_ERROR, "Stored file size does not match its record")
    except FileNotFoundError:
        return json_response(ResponseCode.NOT_FOUND, "File data not found in storage")


# ---------------------------------------------------------------------------
# DELETE /v1/files/{file_id} — soft delete
# ---------------------------------------------------------------------------

@router.delete("/files/{file_id}")
async def delete_file(
    file_id: str,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Soft-delete a file."""
    record = db.execute(
        select(FileRecord).where(FileRecord.id == file_id)
    ).scalar_one_or_none()

    if not record or record.status != "active":
        return json_response(ResponseCode.NOT_FOUND, "File not found")

    workspace = _resolve_workspace(db, str(record.workspace_id))
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    may_read, may_act = _rights(db, workspace, _viewer_for(db, workspace, x_workspace_token, authorization))
    if not may_read(record):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    if not may_act(record):
        return json_response(ResponseCode.FORBIDDEN, "No access to this file")

    record.status = "deleted"
    revoke_file_links(db, [record.id])

    event = FileChange(
        type=FileChangeKind.DELETED,
        source="human:user",
        target="core",
        payload={
            "file_id": file_id,
            "filename": record.filename,
        },
    )
    if stage_file_change(db, workspace, event, token=x_workspace_token or workspace.password_hash):
        db.commit()

    return success_response({"id": file_id, "status": "deleted"})
