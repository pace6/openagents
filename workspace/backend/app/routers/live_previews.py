"""Live previews: a running web server (usually an agent's dev server behind a
tunnel) shown in the artifact panel at full resolution.

A preview is a small workspace file holding the URL, so it inherits the
thread's access rules, artifact listing, pinning and sharing like any other
file. The viewer's own browser loads the URL in a sandboxed frame; nothing is
proxied. The status probe is the only server-side request, and it goes through
the SSRF-safe fetcher.
"""
import logging
from typing import Literal, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.boundary.files import EventRecorder, file_publications, file_reader, rejection_status
from app.business.file_publications import (
    LIVE_PREVIEW_TYPE, LOOPBACK, MAX_PREVIEW_URL as MAX_URL, PreviewRequest, live_preview_of,
)
from app.business.file_writes import FileWriter
from app.business.files import FileRejected, RequestCredential
from app.database import get_db
from app.models import BrowserTab, FileRecord
from app.net_security import UnsafeURLError, safe_fetch
from app.response import success_response
from app.routers.files import _viewer_for
from app.routers.sharing import _load
from app.storage import get_file_store

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/v1', tags=['live-previews'])
# Statuses a tunnel or proxy returns when the server behind it is gone.
DOWN_STATUSES = {502, 503, 504, 521, 522, 523, 530}


def refused(exc: FileRejected) -> HTTPException:
    return HTTPException(rejection_status(exc), exc.message)


class PublishLivePreview(BaseModel):
    network: str
    url: str = Field(max_length=MAX_URL)
    title: Optional[str] = Field(None, max_length=120)
    channel_name: Optional[str] = None
    source: Optional[str] = None
    visibility: Literal['private', 'public', 'inherit'] = 'inherit'


def readable(db, ctx, preview_id):
    """The live preview the caller may read (a Files Publication)."""
    try:
        with file_publications(db, ctx.wid) as publications:
            return publications.publication(file_reader(ctx.viewer), preview_id, LIVE_PREVIEW_TYPE)
    except FileRejected as exc:
        raise refused(exc)


def opened_preview(db, ctx, found) -> dict:
    """The URL and title the readable preview's stored content holds."""
    try:
        with file_publications(db, ctx.wid) as publications:
            preview = publications.live_preview(found)
    except FileRejected as exc:
        raise refused(exc)
    return {'url': preview.url, 'title': preview.title}


def read_preview(row) -> dict:
    """A stored preview's URL and title, for a record found without a reader (preview_for_url)."""
    try:
        data = get_file_store().read(row.storage_key)
    except (ValueError, KeyError, TypeError, RuntimeError, OSError):
        raise HTTPException(404, 'Live preview not available.')
    try:
        preview = live_preview_of(data)
    except FileRejected as exc:
        raise refused(exc)
    return {'url': preview.url, 'title': preview.title}


def origin_of(url: str) -> Optional[str]:
    try:
        parts = urlsplit((url or '').strip())
        return f"{parts.scheme.lower()}://{(parts.hostname or '').lower()}:{parts.port or (443 if parts.scheme == 'https' else 80)}" if parts.hostname else None
    except ValueError:
        return None


def preview_for_url(db, workspace_id: str, url: str):
    """An agent's live preview of the site `url` is on, if any: (id, title) or None.

    Only agents' previews count: a page a person opened in the panel (any
    public site) must not stop agents using a browser tab there."""
    origin = origin_of(url)
    if not origin or not origin.startswith(('https://', 'http://')):
        return None
    rows = db.execute(select(FileRecord).where(FileRecord.workspace_id == workspace_id,
        FileRecord.content_type == LIVE_PREVIEW_TYPE, FileRecord.status == 'active',
        FileRecord.uploaded_by.like('openagents:%'))
        .order_by(FileRecord.created_at.desc()).limit(200)).scalars().all()
    for row in rows:
        try:
            data = read_preview(row)
        except HTTPException:
            continue
        if origin_of(data['url']) == origin:
            return row.id, data['title']
    return None


def publish_live_preview(body: PublishLivePreview, preview_id, db, token, authorization):
    """Boundary of Files' publish_live_preview: translates the request and the answer."""
    ctx, error = _load(db, body.network, token, authorization)
    if error: return error
    ctx.viewer = _viewer_for(db, ctx.workspace, token, authorization, body.source)
    writer = FileWriter(file_reader(ctx.viewer), RequestCredential(token, authorization), body.source)
    request = PreviewRequest(body.url, body.title, body.channel_name, body.visibility)
    try:
        with file_publications(db, ctx.wid) as publications:
            published = publications.publish_live_preview(writer, preview_id, request)
    except FileRejected as exc:
        raise refused(exc)
    EventRecorder(db, ctx.workspace, token).record([published.change])
    return ctx.workspace, ctx.viewer.is_agent, {'id': published.record.id, 'title': published.title, 'url': published.url}


async def close_duplicate_tabs(db, workspace, url: str, token) -> list:
    """Close agents' browser tabs on the previewed site: the preview replaces
    them, and each one holds one of the workspace's few awake tabs."""
    from app.routers.browser import close_tab_now
    origin = origin_of(url)
    tabs = db.execute(select(BrowserTab).where(BrowserTab.workspace_id == str(workspace.id),
        BrowserTab.status == 'active', BrowserTab.created_by.like('openagents:%'))).scalars().all()
    closed = []
    for tab in tabs:
        if origin_of(tab.url) != origin:
            continue
        try:
            if await close_tab_now(db, workspace, tab.id, token) is not None:
                closed.append(tab.id)
        except Exception as exc:  # the preview is already saved; a stuck tab is swept later
            logger.warning('Could not close browser tab %s duplicating a live preview: %s', tab.id, exc)
    return closed


async def publish_and_tidy(body, preview_id, db, token, authorization):
    # Bundle storage and the separate file change record use synchronous I/O.
    result = await run_in_threadpool(publish_live_preview, body, preview_id, db, token, authorization)
    if not isinstance(result, tuple):
        return result
    workspace, by_agent, data = result
    # An agent's preview replaces its tabs on that site; a page a person opens
    # in the panel leaves agents' tabs alone.
    data['closed_browser_tabs'] = await close_duplicate_tabs(db, workspace, data['url'], token) if by_agent else []
    return success_response(data)


@router.post('/live-previews')
async def create_live_preview(body: PublishLivePreview, db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    return await publish_and_tidy(body, None, db, x_workspace_token, authorization)


@router.put('/live-previews/{preview_id}')
async def update_live_preview(preview_id: str, body: PublishLivePreview, db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    return await publish_and_tidy(body, preview_id, db, x_workspace_token, authorization)


@router.get('/live-previews/{preview_id}')
def get_live_preview(preview_id: str, network: str = Query(...), db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, error = _load(db, network, x_workspace_token, authorization)
    if error: return error
    found = readable(db, ctx, preview_id)
    preview = opened_preview(db, ctx, found)
    with file_publications(db, ctx.wid) as publications:
        can_update = publications.may_update(found)
    return success_response({'id': found.record.id, **preview, 'can_update': can_update})


def frame_blocked(headers) -> bool:
    """True when the page refuses to be shown inside another site."""
    xfo = (headers.get('x-frame-options') or '').strip().lower()
    if xfo in ('deny', 'sameorigin'):
        return True
    for directive in (headers.get('content-security-policy') or '').split(';'):
        name, _, value = directive.strip().partition(' ')
        if name.lower() == 'frame-ancestors':
            sources = value.split()
            return '*' not in sources and 'https:' not in sources
    return False


async def probe(url: str) -> dict:
    """Is the server answering, and will it render in a frame?"""
    if (urlsplit(url).hostname or '').lower() in LOOPBACK:
        return {'state': 'local', 'status_code': None, 'embeddable': None}
    try:
        result = await safe_fetch(url, max_bytes=16384, timeout=8.0, truncate=True,
                                  headers={'Accept': 'text/html,*/*'})
    except UnsafeURLError as exc:
        # A private address is reachable only from its own network: we cannot
        # tell, so do not claim it is down.
        if exc.code in ('BLOCKED_PRIVATE_ADDRESS', 'BLOCKED_PORT'):
            return {'state': 'unknown', 'status_code': None, 'embeddable': None}
        return {'state': 'down', 'status_code': None, 'embeddable': None}
    except (httpx.HTTPError, OSError):
        return {'state': 'down', 'status_code': None, 'embeddable': None}
    code = result.status_code
    return {'state': 'down' if code in DOWN_STATUSES else 'up', 'status_code': code,
            'embeddable': not frame_blocked(result.headers)}


@router.get('/live-previews/{preview_id}/status')
async def live_preview_status(preview_id: str, network: str = Query(...), db: Session = Depends(get_db), x_workspace_token: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    ctx, error = _load(db, network, x_workspace_token, authorization)
    if error: return error
    url = opened_preview(db, ctx, readable(db, ctx, preview_id))['url']
    db.close()
    return success_response({'url': url, **(await probe(url))})
