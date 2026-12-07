"""Static projects are one versioned file/ACL, including every referenced asset."""
import base64
import hashlib
import io
import json
import mimetypes
import secrets
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.boundary.files import EventRecorder, file_publications, file_reader, rejection_status
from app.business.file_publications import PROJECT_TYPE, ProjectRequest, project_revision
from app.business.file_writes import FileWriter
from app.business.files import FileRejected, RequestCredential
from app.database import get_db
from app.models import FileRecord, ProjectPreviewTicket, Workspace, WorkspaceMember
from app.response import success_response
from app.routers.sharing import _load
from app.routers.files import _viewer_for
from app.services.access_model import Principal, can_read_file, workspace_human_roles
from app.services.web_project_archive import (
    MANIFEST, MAX_BYTES, MAX_FILES, InvalidProjectArchive, open_archive as unpack_archive, valid_path, with_storage_shim,
)
from app.storage import get_file_store

router = APIRouter(prefix='/v1', tags=['web-projects'])


class ProjectAsset(BaseModel):
    path: str = Field(max_length=512)
    content_base64: str = Field(max_length=MAX_BYTES * 4 // 3 + 4)


class PublishProject(BaseModel):
    network: str
    title: str = Field(min_length=1, max_length=120)
    entrypoint: str = 'index.html'
    files: list[ProjectAsset] = Field(min_length=1, max_length=MAX_FILES)
    channel_name: Optional[str] = None
    source: Optional[str] = None
    visibility: Literal['private', 'public', 'inherit'] = 'private'
    expected_revision: Optional[str] = None


def bundle(body):
    """The project's bundle, from the request's files; refused as "invalid" for a bad project."""
    if not valid_path(body.entrypoint) or not body.entrypoint.lower().endswith(('.html', '.htm')):
        raise FileRejected('invalid', 'Choose an HTML entry page inside the project.')
    out = io.BytesIO(); total = 0; paths = set()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_STORED) as archive:
        for asset in body.files:
            if not valid_path(asset.path) or asset.path in paths:
                raise FileRejected('invalid', 'Project paths must be unique, relative, and exclude hidden files and dependency folders.')
            try:
                data = base64.b64decode(asset.content_base64, validate=True)
            except Exception:
                raise FileRejected('invalid', 'Invalid file content.')
            total += len(data)
            if total > MAX_BYTES:
                raise FileRejected('invalid', 'Projects may contain up to 25 MB of files.')
            archive.writestr(asset.path, data); paths.add(asset.path)
        if body.entrypoint not in paths:
            raise FileRejected('invalid', 'The entry page was not included in the project.')
        archive.writestr(MANIFEST, json.dumps({'entrypoint': body.entrypoint, 'files': sorted(paths)}))
    return out.getvalue()


def read_archive(record):
    """Validate even bundles uploaded through the generic file API."""
    try:
        data = get_file_store().read(record.storage_key)
    except (ValueError, KeyError, TypeError, RuntimeError, OSError):
        raise HTTPException(404, 'Project bundle is unavailable or invalid.')
    return open_archive(data)


def open_archive(data):
    try:
        return unpack_archive(data)
    except InvalidProjectArchive as exc:
        raise HTTPException(404, str(exc)) from exc


def revision(record):
    return project_revision(record)


def refused(exc: FileRejected) -> HTTPException:
    return HTTPException(rejection_status(exc), exc.message)


def readable(db, ctx, project_id):
    """The project the caller may read, and its held reader: (record, Publication)."""
    try:
        with file_publications(db, ctx.wid) as publications:
            found = publications.publication(file_reader(ctx.viewer), project_id, PROJECT_TYPE)
    except FileRejected as exc:
        raise refused(exc)
    return found.record, found


def may_update(db, ctx, found) -> bool:
    with file_publications(db, ctx.wid) as publications:
        return publications.may_update(found)


def publish_web_project(body, project_id, db, token, authorization):
    """Boundary of Files' publish_web_project: translates the request and the answer. Old preview
    tickets are invalidated by the version check in project_asset."""
    ctx, error = _load(db, body.network, token, authorization)
    if error: return error
    ctx.viewer = _viewer_for(db, ctx.workspace, token, authorization, body.source)
    writer = FileWriter(file_reader(ctx.viewer), RequestCredential(token, authorization), body.source)
    request = ProjectRequest(body.title, body.channel_name, body.visibility, body.expected_revision,
                             lambda: bundle(body))
    try:
        with file_publications(db, ctx.wid) as publications:
            published = publications.publish_web_project(writer, project_id, request)
    except FileRejected as exc:
        raise refused(exc)
    EventRecorder(db, ctx.workspace, token).record([published.change])
    row = published.record
    return success_response({'id': row.id, 'filename': row.filename, 'revision': revision(row), 'entrypoint': body.entrypoint, 'file_count': len(body.files)})


@router.post('/web-projects')
def create_project(body: PublishProject, db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    return publish_web_project(body, None, db, x_workspace_token, authorization)


@router.put('/web-projects/{project_id}')
def update_project(project_id: str, body: PublishProject, db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    return publish_web_project(body, project_id, db, x_workspace_token, authorization)


@router.get('/web-projects/{project_id}')
def project_info(project_id: str, network: str = Query(...), db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, error = _load(db, network, x_workspace_token, authorization)
    if error: return error
    row, _ = readable(db, ctx, project_id)
    return success_response({'id':row.id, 'revision':revision(row)})


@router.post('/web-projects/{project_id}/preview')
def preview_project(project_id: str, network: str = Query(...), db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, error = _load(db, network, x_workspace_token, authorization)
    if error: return error
    row, found = readable(db, ctx, project_id)
    archive, manifest = read_archive(row)
    archive.close()
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    db.execute(delete(ProjectPreviewTicket).where(ProjectPreviewTicket.expires_at < now))
    db.add(ProjectPreviewTicket(id=hashlib.sha256(token.encode()).hexdigest(), file_id=row.id,
        storage_key=row.storage_key, principal={'kind':ctx.viewer.kind, 'email':ctx.viewer.email, 'agent_name':ctx.viewer.agent_name},
        expires_at=now + timedelta(hours=1)))
    db.commit()
    return success_response({'id':row.id, 'revision':revision(row), 'entrypoint':manifest['entrypoint'],
        'files':manifest['files'], 'can_update':may_update(db, ctx, found),
        'preview_path':f"/v1/project-preview/{token}/{quote(manifest['entrypoint'], safe='/')}", 'expires_in':3600})


@router.get('/project-preview/{ticket}/{asset_path:path}')
def project_asset(ticket: str, asset_path: str, request: Request, db: Session = Depends(get_db)):
    denied = HTTPException(404, 'Preview expired or unavailable. Refresh the preview to continue.')
    grant = db.get(ProjectPreviewTicket, hashlib.sha256(ticket.encode()).hexdigest())
    if not grant or grant.expires_at.replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc): raise denied
    row = db.get(FileRecord, grant.file_id)
    if not row or row.status != 'active' or row.storage_key != grant.storage_key: raise denied
    ws = db.get(Workspace, row.workspace_id)
    if not ws or ws.status == 'deleted': raise denied
    p = grant.principal
    viewer = Principal(p['kind'], email=p.get('email'), agent_name=p.get('agent_name'), workspace_id=ws.id)
    if viewer.kind == 'human':
        viewer.role = workspace_human_roles(db, ws).get(viewer.email)
        if not viewer.role: raise denied
    elif viewer.is_agent:
        member = db.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == ws.id, WorkspaceMember.agent_name == viewer.agent_name)).scalar_one_or_none()
        if not member: raise denied
        viewer.owner_email = member.owner_email
    if not can_read_file(db, str(ws.id), viewer, row): raise denied
    if not valid_path(asset_path): raise denied
    archive, _ = read_archive(row)
    with archive:
        try: content = archive.read(asset_path)
        except KeyError: raise denied
    mime = mimetypes.guess_type(asset_path)[0] or 'application/octet-stream'
    if asset_path.endswith(('.js', '.mjs')): mime = 'text/javascript'
    if mime == 'text/html': content = with_storage_shim(content)
    # A host source inherits the page protocol, including behind TLS proxies.
    asset_base = request.url.netloc + f'/v1/project-preview/{ticket}/'
    # Also sandbox direct navigation: project scripts never gain the app origin.
    return Response(content, media_type=mime, headers={
        'Content-Security-Policy': f"sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' {asset_base}; style-src 'unsafe-inline' {asset_base}; img-src {asset_base} data: blob:; font-src {asset_base} data:; media-src {asset_base} blob: data:; connect-src {asset_base}; frame-src 'none'; worker-src 'none'; form-action 'none'; base-uri 'none'",
        'Access-Control-Allow-Origin':'*', 'Cache-Control':'no-store', 'Referrer-Policy':'no-referrer',
        'X-Content-Type-Options':'nosniff', 'Cross-Origin-Resource-Policy':'cross-origin'})
