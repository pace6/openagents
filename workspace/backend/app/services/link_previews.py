"""Fetch public link metadata after a chat message has been delivered."""

import asyncio
import base64
import hashlib
import io
import json
import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from threading import BoundedSemaphore
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx
from PIL import Image, ImageOps
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app import cache
from app.database import SessionLocal
from app.models import EventRecord
from app.net_security import OUTBOUND_USER_AGENT, UnsafeURLError, safe_fetch

PENDING = "link_preview_pending"
PREVIEW = "link_preview"
_URL = re.compile(r"""https?://[^\s<>"']+""", re.I)
_MAX_URL = 2048
_FETCH_ERRORS = (UnsafeURLError, httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError)
_FETCH_SLOTS = BoundedSemaphore(6)
_TIKTOK_DOMAINS = ("tiktok.com",)
_OEMBED_ENDPOINTS = (
    (("youtube.com", "youtu.be"), "https://www.youtube.com/oembed"),
    (("x.com", "twitter.com"), "https://publish.x.com/oembed"),
    (_TIKTOK_DOMAINS, "https://www.tiktok.com/oembed"),
    (("spotify.com", "spotify.link"), "https://open.spotify.com/oembed"),
    (("vimeo.com",), "https://vimeo.com/api/oembed.json"),
)
_META_DOMAINS = ("facebook.com", "fb.com", "fb.watch", "fb.me", "instagram.com", "instagr.am", "ig.me")
logger = logging.getLogger(__name__)


def first_link(content: object) -> str | None:
    if not isinstance(content, str):
        return None
    for match in _URL.finditer(content):
        link = match.group().rstrip(".,!?;:")
        # Remove enclosing chat/Markdown punctuation while keeping balanced
        # parentheses in URLs such as a Wikipedia article name.
        while link.endswith((")", "]", "}")):
            close = link[-1]
            if link.count(close) <= link.count({")": "(", "]": "[", "}": "{"}[close]):
                break
            link = link[:-1]
        if len(link) > _MAX_URL or "\\" in link:
            continue
        try:
            parsed = urlsplit(link)
            if parsed.hostname and parsed.username is None and parsed.port != 0:
                return urlunsplit(parsed._replace(fragment=""))
        except ValueError:
            continue
    return None


def _text(value: object, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _on_domains(url: str, domains: tuple[str, ...]) -> bool:
    host = (urlsplit(url).hostname or "").rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _resolve_url(base: str, value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_URL:
        return None
    try:
        resolved = urljoin(base, value.strip())
        return resolved if len(resolved) <= _MAX_URL else None
    except ValueError:
        return None


@dataclass(frozen=True)
class _Metadata:
    title: str = ""
    description: str = ""
    site_name: str = ""
    image_url: str | None = None


_EMPTY = _Metadata()


class _Head(HTMLParser):
    def __init__(self):
        super().__init__()
        self.og: dict[str, str] = {}
        self.description = ""
        self.title: list[str] = []
        self.oembed_href: str | None = None
        self.in_title = False
        self.done = False

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.done = True
        if self.done:
            return
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            attributes = dict(attrs)
            prop = (attributes.get("property") or attributes.get("name") or "").lower()
            value = (attributes.get("content") or "").strip()
            if value and prop in ("og:title", "og:description", "og:image", "og:site_name"):
                self.og.setdefault(prop, value)
            elif value and prop == "description" and not self.description:
                self.description = value
        elif tag == "link" and not self.oembed_href:
            attributes = dict(attrs)
            rel = (attributes.get("rel") or "").lower().split()
            mime = (attributes.get("type") or "").lower().strip()
            if "alternate" in rel and mime == "application/json+oembed":
                self.oembed_href = attributes.get("href")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag == "head":
            self.done = True

    def handle_data(self, data):
        if self.in_title and not self.done:
            self.title.append(data)


def _page_user_agent(url: str) -> str:
    # TikTok serves its Open Graph page to recognized preview crawlers.
    return "Twitterbot/1.0" if _on_domains(url, _TIKTOK_DOMAINS) else OUTBOUND_USER_AGENT


async def _fetch(url, *, accept, max_bytes, deadline, truncate=False, user_agent_for_url=None):
    async with asyncio.timeout(deadline):
        return await safe_fetch(
            url, max_bytes=max_bytes, timeout=deadline, truncate=truncate, allow_encoded=False,
            headers={"Accept": accept, "Accept-Encoding": "identity", "User-Agent": OUTBOUND_USER_AGENT},
            user_agent_for_url=user_agent_for_url,
        )


def _jpeg(content: bytes) -> str | None:
    try:
        with Image.open(io.BytesIO(content), formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
            if image.width * image.height > 16_000_000:
                return None
            thumb = ImageOps.exif_transpose(image)
            thumb.thumbnail((384, 256))
            rgba = thumb.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            for quality in (75, 55):
                result = io.BytesIO()
                rgb.save(result, "JPEG", quality=quality, optimize=True)
                if result.tell() <= 24_576:
                    return "data:image/jpeg;base64," + base64.b64encode(result.getvalue()).decode("ascii")
    except (Image.DecompressionBombError, OSError, ValueError):
        pass
    return None


async def _thumbnail(url: str) -> str | None:
    try:
        image = await _fetch(url, accept="image/*", max_bytes=3 * 1024 * 1024, deadline=2.5)
        if image.status_code == 200 and image.content_type in (
            "image/jpeg", "image/png", "image/webp", "image/gif",
        ):
            return _jpeg(image.content)
    except _FETCH_ERRORS:
        pass
    return None


async def _read_page(url: str) -> tuple[_Head, str] | None:
    try:
        page = await _fetch(
            url, accept="text/html, application/xhtml+xml", max_bytes=256 * 1024,
            deadline=4, truncate=True, user_agent_for_url=_page_user_agent,
        )
        if page.status_code != 200 or page.content_type not in ("text/html", "application/xhtml+xml"):
            return None
        parser = _Head()
        parser.feed(page.content.decode("utf-8-sig", errors="replace"))
        return parser, page.final_url
    except _FETCH_ERRORS:
        return None


def _open_graph(parser: _Head, page_url: str) -> _Metadata:
    return _Metadata(
        title=_text(parser.og.get("og:title") or "".join(parser.title), 180),
        description=_text(parser.og.get("og:description") or parser.description, 280),
        site_name=_text(parser.og.get("og:site_name") or urlsplit(page_url).hostname, 90),
        image_url=_resolve_url(page_url, parser.og.get("og:image")),
    )


async def _oembed(endpoint: str) -> _Metadata:
    try:
        if _on_domains(endpoint, _META_DOMAINS):
            return _EMPTY
        response = await _fetch(
            endpoint, accept="application/json, application/json+oembed", max_bytes=64 * 1024, deadline=3,
        )
        if response.status_code != 200 or response.content_type not in ("application/json", "application/json+oembed"):
            return _EMPTY
        data = json.loads(response.content)
        if isinstance(data, dict) and data.get("type") in ("link", "photo", "video", "rich"):
            return _Metadata(
                title=_text(data.get("title"), 180),
                description=_text(data.get("author_name"), 180),
                site_name=_text(data.get("provider_name"), 90),
                image_url=_resolve_url(response.final_url, data.get("thumbnail_url")),
            )
    except (*_FETCH_ERRORS, RecursionError):
        pass
    return _EMPTY


async def _load_preview(url: str) -> dict | None:
    endpoint = next((endpoint for domains, endpoint in _OEMBED_ENDPOINTS if _on_domains(url, domains)), None)
    embed = await _oembed(f"{endpoint}?{urlencode({'url': url})}") if endpoint else _EMPTY
    graph = _EMPTY
    if not embed.title or not embed.image_url:
        page = await _read_page(url)
        if page:
            parser, page_url = page
            graph = _open_graph(parser, page_url)
            if not endpoint and not _on_domains(url, _META_DOMAINS) and not _on_domains(page_url, _META_DOMAINS):
                if discovered := _resolve_url(page_url, parser.oembed_href):
                    embed = await _oembed(discovered)

    title = embed.title or graph.title or embed.description
    if not title:
        return None
    preview = {
        "url": url,
        "title": title,
        "description": embed.description if embed.description != title and embed.description else graph.description,
        "site_name": embed.site_name or graph.site_name or urlsplit(url).hostname or "",
    }
    image_url = embed.image_url or graph.image_url
    if image_url and (image := await _thumbnail(image_url)):
        preview["image"] = image
    return preview


def _cached_preview(url: str) -> dict | None:
    # Re-fetch TikTok cards cached before its Open Graph page was available.
    prefix = "link-preview:tiktok:v1:" if _on_domains(url, _TIKTOK_DOMAINS) else "link-preview:v2:"
    key = prefix + hashlib.sha256(url.encode()).hexdigest()
    return cache.json_singleflight(
        key, lambda preview: 86400 if preview else 600,
        lambda: asyncio.run(_load_preview(url)),
    )


def _finish(workspace_id: str, event_id: str, preview: dict | None) -> None:
    from app.routers.events import _invalidate_poll_cache

    with SessionLocal() as db:
        record = db.execute(select(EventRecord).where(
            EventRecord.network_id == workspace_id, EventRecord.id == event_id,
            EventRecord.type == "workspace.message.posted",
        ).with_for_update()).scalar_one_or_none()
        if not record or not (record.metadata_ or {}).get(PENDING):
            return
        metadata = dict(record.metadata_)
        del metadata[PENDING]
        metadata[PREVIEW] = preview
        record.metadata_ = metadata
        event = {"id": record.id, "type": record.type, "source": record.source,
                 "target": record.target, "payload": record.payload, "metadata": metadata,
                 "timestamp": record.timestamp, "visibility": record.visibility or "channel"}
        db.commit()
    _invalidate_poll_cache(workspace_id, event["type"])
    cache.publish_event(f"ws:{workspace_id}:events", json.dumps(event, default=str).encode())


def _populate(workspace_id: str, event_id: str, url: str) -> None:
    preview = None
    try:
        if _FETCH_SLOTS.acquire(blocking=False):
            try:
                preview = _cached_preview(url)
            finally:
                _FETCH_SLOTS.release()
    except Exception as exc:
        logger.warning("Link preview failed for message %s: %s", event_id, type(exc).__name__)
    try:
        _finish(workspace_id, event_id, preview)
    except Exception as exc:
        logger.warning("Link preview could not update message %s: %s", event_id, type(exc).__name__)


async def alongside(other_tasks, workspace_id: str, event_id: str, url: str) -> None:
    # Starlette normally awaits background jobs in order. Keep push, routing
    # and agent jobs moving while the public site is fetched.
    await asyncio.gather(other_tasks(), run_in_threadpool(_populate, workspace_id, event_id, url))
