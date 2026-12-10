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
import logging
import re
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.business.file_writes import (
    CONFLICT_MODES, UPLOADER, FileWriter, SentBytes, SentUrl, SingleUpload, folder_rename_changes_nothing,
)
from app.business.files import BrowseQuery, FileQuery, FileRejected, RequestCredential, basename as _basename
from app.business.files import normalize_folder_path as _normalize_folder_path
from app.business.room_routing import HumanMentionRule
from app.boundary.files import (
    EventRecorder, file_details, file_reader, poster_image, file_reads, file_writes, located_file, rejection_status,
)
from app.config import config
from app.database import get_db
from app.business.file_types import FILTER_GROUPS, KIND_GROUPS, kind_for, video_type
from app.net_security import OUTBOUND_USER_AGENT
from app.models import Workspace
from app.response import ResponseCode, json_response, success_response
from app.services.message_staging import try_stage_message
from app.routers.network import (
    _resolve_workspace,
    _verify_workspace_access,
)
from app.services.access_model import agent_name_from_source
from app.services.visibility import resolve_viewer
from app.storage import StoredSizeMismatch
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


def _writer(db, workspace, token, authorization, source=None) -> FileWriter:
    """The caller of a write, and the `source` it names (the agent a machine credential claims,
    the owner of a machine's new record and the event source)."""
    return FileWriter(file_reader(_viewer_for(db, workspace, token, authorization, source)),
                      RequestCredential(token, authorization), source)


def _refused(exc: FileRejected):
    return json_response(ResponseCode(rejection_status(exc)), exc.message, data=exc.data)


def _events(db, workspace, token) -> EventRecorder:
    """Records committed changes with the request's Workspace token, else the shared Workspace
    credential read again for each event."""
    return EventRecorder(db, workspace, token)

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
# themselves are Files' writes (business/file_writes.py), which the bots' tools share.
# ---------------------------------------------------------------------------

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

    writer = _writer(db, workspace, x_workspace_token, authorization, request.source)
    try:
        # Keeps the folder even when its separate change record is refused. The save holds the
        # event loop, so no other request runs between the name check and the record.
        with file_writes(db, workspace.id) as writes:
            change = writes.make_folder(writer, path)
    except FileRejected as exc:
        return _refused(exc)

    _events(db, workspace, x_workspace_token).record([change])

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
    try:
        if folder_rename_changes_nothing(path, new_path):
            return success_response({"path": new_path, "updated": 0})
    except FileRejected as exc:
        return _refused(exc)

    workspace = _resolve_workspace(db, request.network)
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    writer = _writer(db, workspace, x_workspace_token, authorization, request.source)
    try:
        # Saves the prefix rewrite before its separate change record.
        with file_writes(db, workspace.id) as writes:
            count, change = writes.rename_folder(writer, path, new_path)
    except FileRejected as exc:
        return _refused(exc)

    if change is not None:
        _events(db, workspace, x_workspace_token).record([change])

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

    writer = _writer(db, workspace, x_workspace_token, authorization, source)
    try:
        # Saves the soft-delete before its separate change record.
        with file_writes(db, workspace.id) as writes:
            count, change = writes.delete_folder(writer, folder)
    except FileRejected as exc:
        return _refused(exc)

    _events(db, workspace, x_workspace_token).record([change])

    return success_response({"path": folder, "deleted": count})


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

    writer = _writer(db, workspace, x_workspace_token, authorization, source)
    result = await _upload(db, workspace, writer,SingleUpload(
        SentBytes(filename, data, content_type), channel_name, dm_with, visibility, uploaded_by, UPLOADER))
    if isinstance(result, Response):
        return result
    record = result.record

    return success_response({
        "id": record.id,
        "filename": result.filename,
        "content_type": content_type,
        "size": result.size,
        "uploaded_by": result.uploaded_by,
        "channel_name": result.room,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        **file_details(db, workspace.id, result.reader, record),
    })


async def _upload(db, workspace, writer: FileWriter, upload: SingleUpload):
    """One uploaded file, or the refusal's response. An assistant note that is gone (410), or
    whose room store cannot be reached (503), is raised as an HTTP error, as it always was."""
    try:
        with file_writes(db, workspace.id) as writes:
            return await writes.upload_file(writer, upload)
    except FileRejected as exc:
        if exc.reason in ("gone", "unavailable"):
            raise HTTPException(rejection_status(exc), exc.message) from exc
        return _refused(exc)


async def _post_attachment_message(
    db: Session,
    workspace: Workspace,
    record,
    caption: Optional[str],
    token: Optional[str],
    *,
    virtual=None,
) -> bool:
    """Post a chat message carrying the file as an inline attachment.

    Same payload shape as the cloud image agents (services/cloud_agent.py),
    which the frontend already renders inline. Returns False when the file
    has no channel to post into.

    It runs after the upload committed, in a second transaction this entry
    owns. A post into an ordinary room stages the message with the request's
    event credential and commits it; a refused message saves nothing and the
    request still answers that the file was posted. A post into an assistant
    note's room is delivered to the note, which commits in its own
    transaction, and then waits for the push. When this transaction fails,
    the upload (and, in an ordinary room, its file event) stays saved and the
    request answers an error.
    """
    if not record.channel_name and virtual is None:
        return False
    mention_rule = HumanMentionRule.ANYWHERE if caption else HumanMentionRule.LEADING_FIRST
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
        from app.boundary.post_audience import tell_about_posted
        from app.boundary.virtual_replies import post_from_runtime

        dm = await post_from_runtime(db, workspace, event, only_if_unanswered=False)
        if dm:
            await asyncio.to_thread(tell_about_posted, str(workspace.id), dm)
    elif await try_stage_message(event, workspace, db, token=token or workspace.password_hash,
                                mention_rule=mention_rule) is not None:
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

    writer = _writer(db, workspace, x_workspace_token, authorization, body.source)
    result = await _upload(db, workspace, writer,SingleUpload(
        SentBytes(body.filename, data, body.content_type), body.channel_name, body.dm_with, body.visibility,
        body.source or "human:user", body.source))
    if isinstance(result, Response):
        return result
    record = result.record

    posted = False
    if body.post_to_channel:
        posted = await _post_attachment_message(db, workspace, record, body.caption, x_workspace_token,
                                                virtual=result.note)

    return success_response({
        "id": record.id,
        "filename": result.filename,
        "content_type": body.content_type,
        "size": result.size,
        "uploaded_by": result.uploaded_by,
        "channel_name": result.room,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "posted_to_channel": posted,
        **file_details(db, workspace.id, result.reader, record),
    })


# ---------------------------------------------------------------------------
# POST /v1/files/from_url — download a URL into workspace storage (for agents)
# ---------------------------------------------------------------------------

# Shared with /v1/fetch (and infrastructure/file_download.fetch_url, which sends it) — see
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

    writer = _writer(db, workspace, x_workspace_token, authorization, body.source)
    result = await _upload(db, workspace, writer,SingleUpload(
        SentUrl(body.url, body.filename), body.channel_name, body.dm_with, body.visibility,
        body.source or "human:user", body.source))
    if isinstance(result, Response):
        return result
    record = result.record

    posted = False
    if body.post_to_channel:
        posted = await _post_attachment_message(db, workspace, record, body.caption, x_workspace_token,
                                                virtual=result.note)

    return success_response({
        "id": record.id,
        "filename": result.filename,
        "content_type": result.content_type,
        "size": result.size,
        "uploaded_by": result.uploaded_by,
        "channel_name": result.room,
        "source_url": body.url,
        "posted_to_channel": posted,
        **file_details(db, workspace.id, result.reader, record),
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

    writer = _writer(db, workspace, x_workspace_token, authorization, source)
    # Same event as POST /files: existing listeners need not learn a second
    # upload route. Each is recorded after the batch commits: a refused event
    # must not cost the user their upload.
    with file_writes(db, workspace.id) as writes:
        batch = await writes.upload_files(writer, folder, files, on_conflict, channel_name, visibility)

    uploaded: list[dict] = []
    for done in batch.files:
        record = done.record
        kind = kind_for(record.filename, record.content_type)
        payload = _file_payload(record, _basename(record.filename), kind, KIND_GROUPS[kind], done.metadata)
        payload["replaced"] = done.replaced
        payload["renamed_from"] = done.name if _basename(record.filename) != done.name else None
        uploaded.append(payload)
    skipped = batch.skipped

    _events(db, workspace, x_workspace_token).record(batch.changes)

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

    writer = _writer(db, workspace, x_workspace_token, authorization, request.source)
    try:
        with file_writes(db, workspace.id) as writes:
            entries, not_found, changes = writes.trash(writer, request.file_ids or [], request.paths or [])
    except FileRejected as exc:
        return _refused(exc)

    _events(db, workspace, x_workspace_token).record(changes)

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
    with file_reads(db, workspace.id) as files:
        entries = files.list_trash(file_reader(_viewer))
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

    writer = _writer(db, workspace, x_workspace_token, authorization, request.source)
    try:
        with file_writes(db, workspace.id) as writes:
            entries, not_found, changes = writes.restore(
                writer, None if request.all else (request.trash_ids or []))
    except FileRejected as exc:
        return _refused(exc)
    if not entries:
        return success_response({"entries": [], "restored_count": 0, "not_found": not_found})

    _events(db, workspace, x_workspace_token).record(changes)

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
    writer = _writer(db, workspace, x_workspace_token, authorization, request.source)
    try:
        with file_writes(db, workspace.id) as writes:
            purged = await writes.purge(writer, None if request.all else (request.trash_ids or []))
    except FileRejected as exc:
        return _refused(exc)

    if purged.change is not None:
        _events(db, workspace, x_workspace_token).record([purged.change])

    return success_response({
        "purged_count": purged.purged,
        "entry_count": purged.entries,
        "storage_errors": purged.storage_errors,
        "not_found": purged.not_found,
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

    # Permission model: a person / identified agent sees owner ∪ grants ∪
    # public ∪ files inheriting from a thread they can read. Machines see all.
    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    with file_reads(db, workspace.id) as files:
        page = files.list_files(file_reader(_viewer), FileQuery(status, channel_name, uploaded_by, offset, limit))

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
                **page.metadata[f.id],
            }
            for f in page.files
        ],
        "total": page.total,
        # Aggregate bytes across the workspace, including private files and
        # recoverable trash. Never derive storage from a viewer-filtered page.
        **({"storage": _storage_payload(page.storage)} if page.storage is not None else {}),
    })


def _storage_payload(usage) -> dict:
    return {
        "used_bytes": usage.active_bytes + usage.trash_bytes,
        "active_bytes": usage.active_bytes,
        "trash_bytes": usage.trash_bytes,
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

def _file_payload(record, relative: str, kind: str, group: str, meta: Optional[dict] = None) -> dict:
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

    _viewer = _viewer_for(db, workspace, x_workspace_token, authorization)
    query = BrowseQuery(path, recursive, include, q, type_group, sort, order, offset, limit)
    try:
        with file_reads(db, workspace.id) as files:
            found = files.browse(file_reader(_viewer), query)
    except FileRejected as exc:
        return json_response(ResponseCode(rejection_status(exc)), exc.message)

    folders = [{"name": f.name, "path": f.path, "relative_path": f.relative_path, "depth": f.depth,
                "file_count": f.file_count, "folder_count": f.folder_count, "total_count": f.total_count}
               for f in found.folders]
    return success_response({
        "path": found.path,
        "recursive": found.recursive,
        "folders": folders,
        "folder_total": len(folders),
        "files": [_file_payload(f.file, f.relative, f.kind, f.group, found.metadata[f.file.id]) for f in found.files],
        "total": found.total,
        "scope_total": sum(found.type_counts.values()),
        "type_counts": found.type_counts,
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

    The same change the bots' workspace_manage_files move makes (Files' move_file):
    the `act` right on the file, a folder that exists (found whatever its
    letter case), and a name nobody else has (409). A viewer cannot.
    """
    try:
        # A folder's `.keep` record is not a file to move: not found (Files decides).
        record = located_file(db, file_id, movable=True)
    except FileRejected as exc:
        return _refused(exc)
    workspace = _resolve_workspace(db, body.network)
    if not workspace or str(workspace.id) != str(record.workspace_id):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")
    writer = _writer(db, workspace, x_workspace_token, authorization, body.source)

    try:
        with file_writes(db, workspace.id) as writes:
            moved = writes.move_file(writer, record, body.path)
    except FileRejected as exc:
        return _refused(exc)
    if moved.change is not None:
        _events(db, workspace, x_workspace_token).record([moved.change])
    return success_response({
        "id": record.id,
        "filename": record.filename,
        "previous_filename": moved.previous,
        "content_type": record.content_type,
        "size": record.size,
        **file_details(db, workspace.id, moved.reader, record),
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
    try:
        record = located_file(db, file_id)
    except FileRejected as exc:
        return _refused(exc)
    workspace = _resolve_workspace(db, body.network)
    if not workspace or str(workspace.id) != str(record.workspace_id):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")
    writer = _writer(db, workspace, x_workspace_token, authorization, None)
    try:
        with file_writes(db, workspace.id) as writes:
            held = writes.set_file_visibility(writer, record, body.visibility)
    except FileRejected as exc:
        return _refused(exc)
    return success_response({
        "id": record.id,
        "filename": record.filename,
        "content_type": record.content_type,
        "size": record.size,
        "uploaded_by": record.uploaded_by,
        "channel_name": record.channel_name,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        **file_details(db, workspace.id, held, record),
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
    try:
        record = located_file(db, file_id)
    except FileRejected as exc:
        return _refused(exc)
    workspace = _resolve_workspace(db, body.network)
    if not workspace or str(workspace.id) != str(record.workspace_id):
        return json_response(ResponseCode.NOT_FOUND, "File not found")
    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")
    writer = _writer(db, workspace, x_workspace_token, authorization, body.source)
    try:
        with file_writes(db, workspace.id) as writes:
            replaced = await writes.replace_file(writer, record, body.content, body.base_sha256)
    except FileRejected as exc:
        return _refused(exc)
    _events(db, workspace, x_workspace_token).record([replaced.change])

    return success_response({
        "id": record.id,
        "filename": record.filename,
        "content_type": record.content_type,
        "size": record.size,
        "uploaded_by": record.uploaded_by,
        "channel_name": record.channel_name,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "sha256": replaced.sha256,
        **file_details(db, workspace.id, replaced.reader, record),
    })


def _readable_file(file_id, token, authorization, db, *, trashed=False, details=False):
    """(opened file, workspace, viewer) of a file the caller may read, or the refusal.

    The record is found first and kept, since the caller's credentials are
    checked against its Workspace; Files then decides on that same record
    whether the caller reads the file.
    """
    try:
        record = located_file(db, file_id, trashed=trashed)
    except FileRejected as exc:
        return json_response(ResponseCode(rejection_status(exc)), exc.message)

    workspace = _resolve_workspace(db, str(record.workspace_id))
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    _viewer = _viewer_for(db, workspace, token, authorization)
    try:
        with file_reads(db, workspace.id) as files:
            opened = files.read_file(file_reader(_viewer), record, details=details)
    except FileRejected as exc:
        return json_response(ResponseCode(rejection_status(exc)), exc.message)

    return opened, workspace, _viewer


def _readable_active_file(file_id, x_workspace_token, authorization, db, *, details=False):
    return _readable_file(file_id, x_workspace_token, authorization, db, details=details)


@router.get("/files/{file_id}/poster")
def file_poster(file_id: str, x_workspace_token: Optional[str] = Header(None),
                authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    from app.services.video_poster import PosterBusy
    result = _readable_active_file(file_id, x_workspace_token, authorization, db)
    if isinstance(result, Response):
        return result
    opened, workspace, viewer = result
    record = opened.file
    if not video_type(record.filename, record.content_type):
        return success_response({"image": None})
    try:
        # The file ACL uses the viewer. Slot ownership uses the verified credential:
        # a workspace or device token holder may choose its X-Agent-Name header.
        return success_response({"image": poster_image(db, workspace.id, opened, viewer, x_workspace_token)})
    except PosterBusy:
        response = json_response(ResponseCode.TOO_MANY_REQUESTS, "Poster worker busy")
        response.headers["Retry-After"] = "1"
        return response


@router.get("/files/{file_id}/info")
def file_info(file_id: str, x_workspace_token: Optional[str] = Header(None),
              authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    result = _readable_active_file(file_id, x_workspace_token, authorization, db, details=True)
    if isinstance(result, Response):
        return result
    opened, _workspace, _viewer = result
    record = opened.file
    return success_response({
        "id": record.id,
        "filename": record.filename,
        "content_type": record.content_type,
        "size": record.size,
        "uploaded_by": record.uploaded_by,
        "channel_name": record.channel_name,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        **opened.metadata,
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
    effective_token = x_workspace_token or token
    # Same as the event stream: a browser element cannot send headers, so the
    # signed-in person rides in the query.
    if not authorization and access_token:
        authorization = f"Bearer {access_token}"
    result = _readable_file(file_id, effective_token, authorization, db, trashed=True)
    if isinstance(result, Response):
        return result
    opened, _workspace, _viewer = result
    record = opened.file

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
    try:
        video = video_type(filename, ct)
        if range_header or video:
            length = record.size
            if span:
                length = span[1] - span[0] + 1
                headers["Content-Range"] = f"bytes {span[0]}-{span[1]}/{record.size}"
            headers["Content-Length"] = str(length)
            return _FileStream(opened.open(span), length, status_code=206 if span else 200,
                               media_type=video or record.content_type, headers=headers)
        return Response(content=opened.load(), media_type=record.content_type, headers=headers)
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
    try:
        record = located_file(db, file_id)
    except FileRejected as exc:
        return _refused(exc)

    workspace = _resolve_workspace(db, str(record.workspace_id))
    if not workspace:
        return json_response(ResponseCode.NOT_FOUND, "Network not found")

    if not _verify_workspace_access(workspace, x_workspace_token, authorization):
        return json_response(ResponseCode.UNAUTHORIZED, "Invalid workspace credentials")

    writer = _writer(db, workspace, x_workspace_token, authorization, None)
    try:
        with file_writes(db, workspace.id) as writes:
            writes.delete_file(writer, record)
    except FileRejected as exc:
        return _refused(exc)

    return success_response({"id": file_id, "status": "deleted"})
