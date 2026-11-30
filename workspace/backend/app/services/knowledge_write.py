# -*- coding: utf-8 -*-
"""
Writing the team's knowledge base: creating, editing and deleting an entry.

The REST API (app/routers/knowledge.py) and the bots' tools
(app/services/bot_knowledge.py) both write through here, so a bot passes the
same checks a person does: the size limit, the folder that must exist, the
unique slug, the `act` right and the refused decision logs.

Each write commits and hands back the event it makes; the caller emits it
(app/routers/network.py: _emit_event), which is what refreshes the web's
knowledge pages.
"""

import logging
import re
from datetime import datetime, timezone
from typing import Callable, Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import KnowledgeEntry, KnowledgeFolder, Workspace
from app.services.access_model import allowed, can_manage, normalize_visibility, resource_for_knowledge
from app.storage import get_file_store
from openagents.core.onm_events import Event

logger = logging.getLogger(__name__)

MAX_CONTENT_SIZE = 1 * 1024 * 1024  # 1 MB


class Refused(Exception):
    """A write the knowledge base turns down, with its HTTP status.

    `plain` marks the folder refusals, which the REST API has always answered
    as FastAPI errors ({"detail": ...}) instead of in its response envelope.
    """

    def __init__(self, status: int, message: str, plain: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.plain = plain


# ---------------------------------------------------------------------------
# Decision logs are off for every connector version.
#
# Agents used to keep one knowledge entry per channel titled
# "Decisions for channel <name>". Every thread and task counts as a channel,
# so this filled workspaces with near-empty pages. Connector 0.2.209 dropped
# the feature, but older connectors still tell their agents to create and
# edit that entry, so the server refuses those writes from anyone who is not a
# person. People can still open, edit and delete the pages that already exist,
# and anyone can delete them.
# ---------------------------------------------------------------------------

_DECISION_LOG_TITLE_PREFIX = "decisions for channel "

DECISION_LOG_DISABLED_MESSAGE = (
    'Decision logs are turned off in this workspace: agents can no longer create or '
    'edit "Decisions for channel ..." knowledge entries. This is expected, not an error. '
    'Do not retry and do not save it under another title; carry on with the task. '
    'The conversation history already keeps what the user confirmed.'
)


def is_decision_log_title(title: Optional[str]) -> bool:
    return bool(title) and title.strip().lower().startswith(_DECISION_LOG_TITLE_PREFIX)


def is_agent_write(viewer, source: Optional[str]) -> bool:
    # The source field alone cannot be trusted: agents that call the API with
    # curl often leave it out, and it then defaults to "human:user". So any
    # caller that is not a person (signed in, or a browser visitor) counts as
    # an agent, which covers token-only calls from every connector version.
    # Cost: a visitor who opens a legacy open workspace by its token link also
    # authenticates with the token alone, so they cannot write these pages either.
    return viewer.kind != "human" or (source or "").strip().startswith("openagents:")


def _refuse_decision_log(ws_id: str, source: Optional[str]) -> Refused:
    logger.info("Refused decision-log write in workspace %s from %s", ws_id, source)
    return Refused(403, DECISION_LOG_DISABLED_MESSAGE)


# ---------------------------------------------------------------------------
# Folders, slugs, owner and visibility
# ---------------------------------------------------------------------------

def folder_path(value: str) -> str:
    path = value.strip().strip("/")
    if len(path) > 500 or (path and any(not p.strip() or p in (".", "..") or p != p.strip() for p in path.split("/"))) or "\\" in path or any(ord(c) < 32 for c in path):
        raise Refused(400, "Choose a folder path without empty names, '.' or '..'.", plain=True)
    return path


def require_folder(db: Session, workspace_id: str, value: str) -> str:
    path = folder_path(value)
    if path and not db.get(KnowledgeFolder, (workspace_id, path)):
        raise Refused(404, "Knowledge folder not found", plain=True)
    return path


def folder_named(db: Session, workspace_id: str, path: str) -> Optional[str]:
    """The existing folder at `path`, its letter case aside: its own path, or None."""
    if not path:
        return None
    if db.get(KnowledgeFolder, (workspace_id, path)):
        return path
    want = path.casefold()
    paths = db.execute(select(KnowledgeFolder.path).where(KnowledgeFolder.workspace_id == workspace_id)).scalars()
    return next((p for p in paths if p.casefold() == want), None)


def make_folder(db: Session, workspace_id: str, value: str) -> str:
    """The folder `value`, added unless it is there already: its path, flushed, not committed.

    Its parent must exist. The caller decides who may (a member, on the web).
    """
    path = folder_path(value)
    if not path:
        raise Refused(400, "Enter a folder name", plain=True)
    require_folder(db, workspace_id, path.rpartition("/")[0])
    # Serialize folder creation so concurrent requests for the same path are idempotent.
    db.execute(select(Workspace).where(Workspace.id == workspace_id).with_for_update()).scalar_one()
    if not db.get(KnowledgeFolder, (workspace_id, path)):
        db.add(KnowledgeFolder(workspace_id=workspace_id, path=path))
        db.flush()
    return path


def slugify(title: str) -> str:
    slug = re.sub(r"[^\w\s-]", "", title.lower())
    slug = re.sub(r"[\s_]+", "-", slug).strip("-")
    return slug[:80] or "untitled"


def unique_slug(db: Session, workspace_id: str, base_slug: str, exclude_id: Optional[str] = None) -> str:
    slug = base_slug
    suffix = 1
    while True:
        query = select(KnowledgeEntry).where(
            KnowledgeEntry.workspace_id == workspace_id,
            KnowledgeEntry.slug == slug,
            KnowledgeEntry.status == "active",
        )
        if exclude_id:
            query = query.where(KnowledgeEntry.id != exclude_id)
        if not db.execute(query).scalar_one_or_none():
            return slug
        suffix += 1
        slug = f"{base_slug}-{suffix}"


def owner_for(viewer, source: Optional[str]) -> Optional[str]:
    if viewer.kind == "human" and viewer.email:
        return f"human:{viewer.email}"
    if viewer.kind == "agent":
        return f"openagents:{viewer.agent_name}"
    src = (source or "").strip()
    return src or None


def visibility_for(viewer, requested: Optional[str]) -> str:
    v = normalize_visibility(requested)
    if v in ("private", "public"):
        return v
    return "public" if viewer.machine else "private"


def _encoded(content: str) -> bytes:
    data = content.encode("utf-8")
    if len(data) > MAX_CONTENT_SIZE:
        raise Refused(400, f"Content too large (max {MAX_CONTENT_SIZE // 1024}KB)")
    return data


def _may_act(db: Session, viewer, ws_id: str) -> Callable[[KnowledgeEntry], bool]:
    return lambda entry: allowed(db, viewer, resource_for_knowledge(entry), "act", ws_id)


# ---------------------------------------------------------------------------
# The writes
# ---------------------------------------------------------------------------

def create(db: Session, ws_id: str, viewer, *, title: str, content: str, folder: str = "",
           description: Optional[str] = None, source: str, visibility: Optional[str] = None):
    """A new entry, owned by `viewer`: (entry, its created event)."""
    data = _encoded(content)
    if is_decision_log_title(title) and is_agent_write(viewer, source):
        raise _refuse_decision_log(ws_id, source)
    path = require_folder(db, ws_id, folder)
    slug = unique_slug(db, ws_id, slugify(title))
    entry_id = str(uuid4())
    storage_key = get_file_store().save(ws_id, entry_id, f"{slug}.md", data)
    entry = KnowledgeEntry(
        id=entry_id,
        workspace_id=ws_id,
        slug=slug,
        folder_path=path,
        title=title,
        description=description,
        storage_key=storage_key,
        content_size=len(data),
        created_by=source,
        owner=owner_for(viewer, source),
        visibility=visibility_for(viewer, visibility),
    )
    db.add(entry)
    db.commit()
    event = Event(type="workspace.knowledge.created", source=source, target="core",
                  payload={"entry_id": entry_id, "slug": slug, "title": title})
    return entry, event


def update(db: Session, ws_id: str, entry: KnowledgeEntry, viewer, *, source: str,
           title: Optional[str] = None, content: Optional[str] = None, description: Optional[str] = None,
           folder: Optional[str] = None, visibility: Optional[str] = None,
           may_act: Optional[Callable[[KnowledgeEntry], bool]] = None) -> Event:
    """Change the fields given (None leaves one as it is): the updated event.

    Editing takes the `act` right (owner, admin, machine, a grant with act, or
    public); changing visibility takes a manager. `may_act` narrows the first
    for a caller with its own rule (a bot others may call).
    """
    if not (may_act or _may_act(db, viewer, ws_id))(entry):
        raise Refused(403, "No access to this knowledge entry")
    # Covers both editing an existing decision log and renaming another entry into one.
    if (is_decision_log_title(entry.title) or is_decision_log_title(title)) and is_agent_write(viewer, source):
        raise _refuse_decision_log(ws_id, source)
    data = _encoded(content) if content is not None else None
    if visibility is not None:
        vis = normalize_visibility(visibility)
        if vis not in ("private", "public"):
            raise Refused(400, "visibility must be 'private' or 'public'")
        if not can_manage(db, viewer, resource_for_knowledge(entry), ws_id):
            raise Refused(403, "Only the entry's owner or an admin can change who sees it")
        entry.visibility = vis
    if folder is not None:
        entry.folder_path = require_folder(db, ws_id, folder)
    if title is not None and title != entry.title:
        entry.slug = unique_slug(db, ws_id, slugify(title), exclude_id=entry.id)
        entry.title = title
    if description is not None:
        entry.description = description
    if data is not None:
        store = get_file_store()
        if entry.storage_key:
            try:
                store.delete(entry.storage_key)
            except Exception:
                pass
        entry.storage_key = store.save(ws_id, entry.id, f"{entry.slug}.md", data)
        entry.content_size = len(data)
    entry.updated_by = source
    entry.updated_at = datetime.now(timezone.utc)
    db.commit()
    return Event(type="workspace.knowledge.updated", source=source, target="core",
                 payload={"entry_id": entry.id, "slug": entry.slug, "title": entry.title})


def delete(db: Session, ws_id: str, entry: KnowledgeEntry, viewer, *, source: str,
           may_act: Optional[Callable[[KnowledgeEntry], bool]] = None) -> Event:
    """Soft-delete the entry (its status becomes "deleted"): the deleted event."""
    if not (may_act or _may_act(db, viewer, ws_id))(entry):
        raise Refused(403, "No access to this knowledge entry")
    entry.status = "deleted"
    entry.updated_at = datetime.now(timezone.utc)
    from app.services.public_shares import revoke as revoke_public_shares
    revoke_public_shares(db, "knowledge", [entry.id])
    db.commit()
    return Event(type="workspace.knowledge.deleted", source=source, target="core",
                 payload={"entry_id": entry.id, "slug": entry.slug})
