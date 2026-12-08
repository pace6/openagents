"""Static projects are one versioned file/ACL, including every referenced asset."""
import mimetypes
from typing import Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.boundary.files import EventRecorder, file_publications, file_reader, project_assets, rejection_status
from app.business.file_publications import (
    MAX_BUNDLE_BYTES as MAX_BYTES, MAX_BUNDLE_FILES as MAX_FILES, PROJECT_TYPE, BundleFile, ProjectRequest,
    project_revision,
)
from app.business.file_writes import FileWriter
from app.business.files import FileRejected, RequestCredential
from app.database import get_db
from app.response import success_response
from app.routers.sharing import _load
from app.routers.files import _viewer_for
from app.services.web_project_archive import with_storage_shim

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


def refused(exc: FileRejected) -> HTTPException:
    return HTTPException(rejection_status(exc), exc.message)


def publish_web_project(body, project_id, db, token, authorization):
    """Boundary of Files' publish_web_project: translates the request and the answer. Old preview
    tickets are invalidated by the bundle check of Files' project_asset."""
    ctx, error = _load(db, body.network, token, authorization)
    if error: return error
    ctx.viewer = _viewer_for(db, ctx.workspace, token, authorization, body.source)
    writer = FileWriter(file_reader(ctx.viewer), RequestCredential(token, authorization), body.source)
    request = ProjectRequest(body.title, body.channel_name, body.visibility, body.expected_revision, body.entrypoint,
                             tuple(BundleFile(f.path, f.content_base64) for f in body.files))
    try:
        with file_publications(db, ctx.wid) as publications:
            published = publications.publish_web_project(writer, project_id, request)
    except FileRejected as exc:
        raise refused(exc)
    EventRecorder(db, ctx.workspace, token).record([published.change])
    row = published.record
    return success_response({'id': row.id, 'filename': row.filename, 'revision': project_revision(row), 'entrypoint': body.entrypoint, 'file_count': len(body.files)})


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
    try:
        with file_publications(db, ctx.wid) as publications:
            info = publications.project_info(file_reader(ctx.viewer), project_id)
    except FileRejected as exc:
        raise refused(exc)
    return success_response({'id':info.id, 'revision':info.revision})


@router.post('/web-projects/{project_id}/preview')
def preview_project(project_id: str, network: str = Query(...), db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, error = _load(db, network, x_workspace_token, authorization)
    if error: return error
    try:
        with file_publications(db, ctx.wid) as publications:
            preview = publications.open_project_preview(file_reader(ctx.viewer), project_id)
    except FileRejected as exc:
        raise refused(exc)
    return success_response({'id':preview.id, 'revision':preview.revision, 'entrypoint':preview.entrypoint,
        'files':preview.files, 'can_update':preview.can_update,
        'preview_path':f"/v1/project-preview/{preview.ticket}/{quote(preview.entrypoint, safe='/')}", 'expires_in':preview.expires_in})


@router.get('/project-preview/{ticket}/{asset_path:path}')
def project_asset(ticket: str, asset_path: str, request: Request, db: Session = Depends(get_db)):
    try:
        with project_assets(db) as publications:
            content = publications.project_asset(ticket, asset_path)
    except FileRejected as exc:
        raise refused(exc)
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
