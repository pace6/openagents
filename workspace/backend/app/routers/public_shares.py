# -*- coding: utf-8 -*-
"""Public "anyone with the link" links to snapshots of thread artifacts.

Workspace links (/<ws>/files/<id>, /<ws>/knowledge/<id>) only work for
members who can already read the artifact. These links are for everyone else:
the person opening one needs no account and no membership, and sees a copy of
the artifact taken when the link was made (app/services/public_shares.py).

  GET    /v1/public-shares?network=&kind=&id=      the live link, if any
  POST   /v1/public-shares                         {network, kind, id, expires_at?} create or refresh
  DELETE /v1/public-shares?network=&kind=&id=      revoke
  POST   /v1/public-shares/requests                an agent asks; a person approves in the thread

  GET    /v1/public/shares/{token}                 metadata, no auth
  GET    /v1/public/shares/{token}/content         the snapshot's bytes (Range supported), no auth
  GET    /v1/public/shares/{token}/assets/{n}      an image a shared document embeds, no auth
  GET    /v1/public/shares/{token}/site/{path}     an HTML page or web project, rendered —
                                                   only on the separate share domain

Only a signed-in person who can manage the artifact (owner, admin, or a holder
of the share right) may create, refresh or revoke a link, and only they get the
token back. ``kind`` is "file" (any file, web projects included) or
"knowledge".

Every public response carries no-referrer, so the token in the page URL never
leaks through a Referer header. Downloads answer as attachments with nosniff
and a sandbox CSP, so a shared HTML or SVG file never runs script in the API
origin. Rendering is served only when the request arrives on
SHARE_CONTENT_HOST, with a CSP that blocks every network request outside the
page's own snapshot and every form submission.
"""

import re
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.boundary.public_shares import artifact_request, public_shares
from app.business.public_shares import (
    PublicShareRefused, PublicShareRequest as ArtifactLinkRequest, ReadPublicAsset, ReadPublicContent,
    ReadPublicInline, ReadPublicMetadata, ReadPublicSite, ReadPublicViewer,
)
from app.config import config
from app.database import get_db
from app.response import ResponseCode, json_response, success_response
from app.services.access_model import agent_name_from_source
from app.services.web_project_archive import with_storage_shim

router = APIRouter(prefix="/v1", tags=["Public shares"])

_STATUS = {400: ResponseCode.BAD_REQUEST, 401: ResponseCode.UNAUTHORIZED, 403: ResponseCode.FORBIDDEN, 404: ResponseCode.NOT_FOUND,
           500: ResponseCode.INTERNAL_ERROR}


class PublicShareCreate(BaseModel):
    network: str
    kind: str
    id: str
    expires_at: Optional[datetime] = None


class PublicShareRequest(BaseModel):
    network: str
    channel: str
    kind: str
    id: str
    expires_at: Optional[datetime] = None
    reason: Optional[str] = None
    source: Optional[str] = None             # "openagents:<agent>"
    requester_email: Optional[str] = None


def _refused(error: PublicShareRefused):
    return json_response(_STATUS[error.status], str(error))


@router.get("/public-shares")
def get_public_share(
    network: str = Query(...),
    kind: str = Query(...),
    id: str = Query(...),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    try:
        with artifact_request(db, network, kind, id, x_workspace_token, authorization) as (shares, artifact):
            return success_response(shares.read_public_share(artifact))
    except PublicShareRefused as error:
        return _refused(error)


@router.post("/public-shares")
def create_public_share(
    body: PublicShareCreate,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    try:
        with artifact_request(db, body.network, body.kind, body.id, x_workspace_token, authorization) as (shares, artifact):
            return success_response(shares.publish_public_share(artifact, body.expires_at))
    except PublicShareRefused as error:
        return _refused(error)


@router.delete("/public-shares")
def revoke_public_share(
    network: str = Query(...),
    kind: str = Query(...),
    id: str = Query(...),
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    try:
        with artifact_request(db, network, kind, id, x_workspace_token, authorization) as (shares, artifact):
            return success_response(shares.revoke_public_share(artifact))
    except PublicShareRefused as error:
        return _refused(error)


@router.post("/public-shares/requests")
def request_public_share(
    body: PublicShareRequest,
    x_workspace_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """An agent asks for a public link. Nothing is published: an approval card
    is posted in the thread, and a person who can manage the artifact decides."""
    source_agent = agent_name_from_source(body.source)
    query = ArtifactLinkRequest(body.channel, source_agent, body.expires_at, body.reason, body.requester_email)
    try:
        with artifact_request(db, body.network, body.kind, body.id, x_workspace_token, authorization,
                              source_agent) as (shares, artifact):
            return success_response(shares.request_public_share(artifact, query))
    except PublicShareRefused as error:
        return _refused(error)


# ---------------------------------------------------------------------------
# Public, no auth
# ---------------------------------------------------------------------------

_NO_REFERRER = {"Referrer-Policy": "no-referrer"}


def _public_error(code: ResponseCode, message: str):
    response = json_response(code, message)
    response.headers.update(_NO_REFERRER)
    return response


@router.get("/public/shares/{token}")
def public_share_info(token: str, db: Session = Depends(get_db)):
    try:
        with public_shares(db) as shares:
            return JSONResponse(success_response(shares.read_token(token, ReadPublicMetadata())), headers=_NO_REFERRER)
    except PublicShareRefused as error:
        return _public_error(ResponseCode.NOT_FOUND, str(error))


_RANGE = re.compile(r"bytes=(\d*)-(\d*)$")


def _download(data: bytes, filename: str, content_type: Optional[str], range_header: Optional[str],
              *, inline: bool = False, sandbox: bool = True) -> Response:
    # A title may hold a newline, which no header can carry.
    filename = re.sub(r"[\x00-\x1f\x7f]", " ", filename).strip() or "download"
    ascii_fallback = filename.encode("ascii", "replace").decode("ascii").replace("?", "_")
    ascii_fallback = ascii_fallback.replace("\\", "_").replace('"', "_")
    headers = {
        "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(filename, safe='')}",
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        **_NO_REFERRER,
    }
    # A sandbox keeps a shared SVG's script from running when opened as a
    # page; a PDF viewer refuses to run inside one, and a PDF has no script.
    if sandbox:
        headers["Content-Security-Policy"] = "sandbox"
    total = len(data)
    m = _RANGE.match((range_header or "").strip())
    if m and (m.group(1) or m.group(2)):
        # Video and audio seek with ranges; one range is all a player asks for.
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
        else:
            start, end = max(total - int(m.group(2)), 0), total - 1
        if start >= total or start > end:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{total}"})
        chunk = data[start:end + 1]
        return Response(content=chunk, status_code=206, media_type=content_type, headers={
            **headers, "Content-Range": f"bytes {start}-{end}/{total}", "Content-Length": str(len(chunk))})
    return Response(content=data, media_type=content_type, headers={**headers, "Content-Length": str(total)})


@router.get("/public/shares/{token}/content")
def public_share_content(token: str, request: Request, db: Session = Depends(get_db)):
    try:
        with public_shares(db) as shares:
            copy = shares.read_token(token, ReadPublicContent())
        return _download(copy.content, copy.filename, copy.content_type, request.headers.get("range"))
    except PublicShareRefused as error:
        return _public_error(ResponseCode.NOT_FOUND, str(error))


@router.get("/public/shares/{token}/assets/{index}")
def public_share_asset(token: str, index: int, db: Session = Depends(get_db)):
    try:
        with public_shares(db) as shares:
            copy = shares.read_token(token, ReadPublicAsset(index))
        return _download(copy.content, copy.filename, copy.content_type, None)
    except PublicShareRefused as error:
        return _public_error(ResponseCode.NOT_FOUND, str(error))


@router.get("/public/shares/{token}/site/{asset_path:path}")
def public_share_site(token: str, asset_path: str, request: Request, db: Session = Depends(get_db)):
    """A shared HTML page or web project, rendered. Only on the share domain:
    on the API's own host this is a 404, so a shared page never runs there."""
    if not _on_share_host(request):
        return _public_error(ResponseCode.NOT_FOUND, "Not found")
    try:
        with public_shares(db) as shares:
            copy = shares.read_token(token, ReadPublicSite(asset_path))
    except PublicShareRefused as error:
        return _public_error(ResponseCode.NOT_FOUND, str(error))
    content, mime = copy.content, copy.content_type
    if mime == "text/html":
        content = with_storage_shim(content)
    asset_base = f"{config.SHARE_CONTENT_HOST}/v1/public/shares/{token}/site/"
    # The same lockdown members' previews get (web_projects.project_asset):
    # scripts run, but nothing may be fetched or submitted outside the copy.
    return Response(content, media_type=mime, headers={
        "Content-Security-Policy": (
            f"sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' {asset_base}; "
            f"style-src 'unsafe-inline' {asset_base}; img-src {asset_base} data: blob:; "
            f"font-src {asset_base} data:; media-src {asset_base} blob: data:; connect-src {asset_base}; "
            "frame-src 'none'; worker-src 'none'; form-action 'none'; base-uri 'none'"),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "cross-origin",
        **_NO_REFERRER,
    })


# ---------------------------------------------------------------------------
# The viewer on the share domain: https://<share host>/<token>
# (ShareHostGuardMiddleware in app/main.py maps /<token>, /<token>/raw,
# /<token>/download and /<token>/assets/<n> onto the routes below)
# ---------------------------------------------------------------------------

def _on_share_host(request: Request) -> bool:
    host = (request.headers.get("host") or "").split(":")[0].lower()
    return bool(config.SHARE_CONTENT_HOST) and host == config.SHARE_CONTENT_HOST


def _html(body: str, status: int = 200) -> Response:
    from app.services.share_viewer import PAGE_CSP
    return Response(body, status_code=status, media_type="text/html; charset=utf-8", headers={
        "Content-Security-Policy": PAGE_CSP, "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", **_NO_REFERRER})


@router.api_route("/public/shares/{token}/view", methods=["GET", "HEAD"])
def public_share_view(token: str, request: Request, db: Session = Depends(get_db)):
    """The page a public link opens. Only on the share domain: it shows what
    a stranger wrote, which must never render on the API's own host."""
    from app.services import share_viewer
    if not _on_share_host(request):
        return _public_error(ResponseCode.NOT_FOUND, "Not found")
    lang = share_viewer.language(request.headers.get("accept-language"))
    try:
        with public_shares(db) as shares:
            view = shares.read_token(token, ReadPublicViewer())
    except PublicShareRefused as error:
        return _html(share_viewer.error_page(str(error), lang), 404)
    fmt = (lambda d: d.strftime("%Y-%m-%d")) if lang == "zh" else (lambda d: f"{d:%b} {d.day}, {d.year}")
    return _html(share_viewer.page(view.link, view.content, lang, fmt))


@router.api_route("/public/shares/{token}/raw", methods=["GET", "HEAD"])
def public_share_raw(token: str, request: Request, db: Session = Depends(get_db)):
    """The image, video, audio or PDF the viewer embeds, served inline (with
    ranges, so media seeks). Never HTML: that is only ever framed from /site/."""
    if not _on_share_host(request):
        return _public_error(ResponseCode.NOT_FOUND, "Not found")
    try:
        with public_shares(db) as shares:
            copy = shares.read_token(token, ReadPublicInline())
        return _download(copy.content, copy.filename, copy.content_type, request.headers.get("range"),
                         inline=True, sandbox=copy.sandbox)
    except PublicShareRefused as error:
        return _public_error(ResponseCode.NOT_FOUND, str(error))
