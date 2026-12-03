# -*- coding: utf-8 -*-
"""
Pictures and web pages sent in one chat, newest first, each with the message
it came in (Pixel Team #101: the phone app's ในห้องนี้).

A room the caller may read, or their own chat with one person. Only chat
messages that were not taken back. A page is an http(s) link written in the
text; the preview the server made for a message's first link
(services/link_previews.py) gives that link its title and picture. Files are
not here: GET /v1/files lists a room's.
"""

import os
import re
from urllib.parse import urlsplit

from sqlalchemy import Text, and_, cast, or_, select
from app.file_types import video_type

from app.services.link_previews import PREVIEW, first_link

KINDS = ("picture", "media", "web")
BATCH = 300
# A page of results looks at this many messages at most; `next` says where to go on.
MAX_READ = 3000
# Thai runs straight on after a link; it belongs to one only inside its path (/wiki/ไทย).
_LINK = re.compile(r"https?://(?:[^\s<>\"'“”`|\\฀-๿]|(?<=[/=_\-฀-๿])[฀-๿])+", re.I)
_CODE = re.compile(r"```[\s\S]*?(?:```|$)|`[^`\n]*`")


def links_in(text) -> list:
    """The links written in a message, outside code, each once, without the punctuation after them."""
    out = []
    for found in _LINK.findall(_CODE.sub(" ", text if isinstance(text, str) else "")):
        url = found.rstrip(".,;:!?*_~ฯ")
        while url.endswith((")", "]")) and url.count("(") + url.count("[") < url.count(")") + url.count("]"):
            url = url[:-1].rstrip(".,;:!?*_~")
        if len(url) > len("https://") and url not in out:
            out.append(url)
    return out


def _pictures(payload: dict) -> list:
    out = []
    for a in payload.get("attachments") if isinstance(payload.get("attachments"), list) else []:
        if not isinstance(a, dict):
            continue
        kind = str(a.get("contentType") or a.get("content_type") or "")
        file_id = str(a.get("fileId") or a.get("file_id") or "")
        if file_id and kind.startswith("image/"):
            out.append({"file_id": file_id, "name": str(a.get("filename") or ""), "content_type": kind})
    return out


def _pages(payload: dict, meta: dict) -> list:
    preview = meta.get(PREVIEW) if isinstance(meta.get(PREVIEW), dict) else None
    # The preview is of the message's first link as the server read it, code included.
    previewed = first_link(payload.get("content")) if preview else None
    out = []
    for url in links_in(payload.get("content")):
        known = preview if previewed and previewed.startswith(url.split("#")[0]) else {}
        out.append({"url": url, "title": known.get("title") or None, "site_name": known.get("site_name") or None,
                    "image": known.get("image") or None})
    return out


_FILE_LINK = re.compile(r'(?:https?://[^\s<>()"\x27]+|(?<![\w/])/(?:v1|[\w-]+)/files/[\w-]+)', re.I)


def _media_ids(payload, hosts):
    ids = []
    for a in payload.get("attachments") if isinstance(payload.get("attachments"), list) else []:
        if isinstance(a, dict):
            ids.append(a.get("fileId") or a.get("file_id"))
    for raw in _FILE_LINK.findall(_CODE.sub(" ", str(payload.get("content") or ""))):
        try:
            url = urlsplit(raw.rstrip(".,;!?"))
        except ValueError:
            continue
        if url.netloc and url.netloc.lower() not in hosts:
            continue
        match = re.fullmatch(r"/(?:v1|[\w-]+)/files/([\w-]+)/?", url.path)
        if match:
            ids.append(match[1])
    return list(dict.fromkeys(i for i in ids if isinstance(i, str)))


def _batch_media(db, wid, viewer, host, rows):
    from app.models import FileRecord
    from app.services.access_model import file_read_clause
    hosts = {host.lower(), urlsplit(os.getenv("PUBLIC_URL", "")).netloc.lower()}
    hosts.update(h.strip().lower() for h in os.getenv("WORKSPACE_FILE_LINK_HOSTS", "").split(",") if h.strip())
    by_message = {e.id: _media_ids(e.payload or {}, hosts) for e in rows}
    ids = {i for found in by_message.values() for i in found}
    if not ids:
        return {}
    result = {}
    for f in db.scalars(select(FileRecord).where(FileRecord.workspace_id == wid, FileRecord.id.in_(ids),
                         FileRecord.status == "active", file_read_clause(db, wid, viewer))):
        mime = (f.content_type or "").lower()
        video = video_type(f.filename, mime)
        if mime.startswith("image/") or video:
            result[f.id] = {"file_id": f.id, "name": f.filename, "content_type": video or mime}
    return {k: [result[i] for i in ids if i in result] for k, ids in by_message.items()}


def list_shared(db, workspace_id: str, kind: str, *, room=None, me=None, person=None, before=None, limit=60, viewer=None, host="") -> dict:
    """{"items": [...], "next": cursor or None}. `before`: the `next` of the page above."""
    from app.models import EventRecord as E
    from app.services.cloud_agent import speaker_label
    if room:
        where = E.target == f"channel/{room}"
    else:
        a, b = f"human:{me}", f"human:{person}"
        where = or_(and_(E.source == a, E.target == b), and_(E.source == b, E.target == a))
    needle = "%image/%" if kind == "picture" else "%http%"
    items, read, cursor = [], 0, before
    while True:
        payload_text = cast(E.payload, Text)
        matches = or_(payload_text.like("%attachments%"), payload_text.like("%/files/%")) if kind == "media" else payload_text.like(needle)
        query = select(E).where(E.network_id == workspace_id, E.type == "workspace.message.posted", where, matches)
        if cursor:
            # Same millisecond, smaller id: a burst of messages is never cut in two.
            query = query.where(or_(E.timestamp < cursor[0], and_(E.timestamp == cursor[0], E.id < cursor[1])))
        rows = db.execute(query.order_by(E.timestamp.desc(), E.id.desc()).limit(BATCH)).scalars().all()
        media = _batch_media(db, workspace_id, viewer, host, rows) if kind == "media" else {}
        for e in rows:
            payload, meta = e.payload or {}, e.metadata_ or {}
            cursor = (e.timestamp, e.id)
            if payload.get("message_type", "chat") != "chat" or meta.get("recalled") or meta.get("routing_assignment"):
                continue
            found = media.get(e.id, []) if kind == "media" else _pictures(payload) if kind == "picture" else _pages(payload, meta)
            items += [{**f, "message_id": e.id, "at": e.timestamp, "source": e.source,
                       "who": speaker_label(e.source or "", payload)} for f in found]
            if len(items) >= limit:
                return {"items": items, "next": f"{cursor[0]}:{cursor[1]}"}
        read += len(rows)
        if len(rows) < BATCH:
            return {"items": items, "next": None}
        if read >= MAX_READ:
            return {"items": items, "next": f"{cursor[0]}:{cursor[1]}"}
