# -*- coding: utf-8 -*-
"""
Writing the team's knowledge base: creating, editing, deleting and restoring
an entry, and renaming or deleting a folder.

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

from sqlalchemy import or_, select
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
    """A slug no other entry has, deleted ones included.

    The table's unique (workspace_id, slug) holds for entries in the trash
    too, so a new entry named like a deleted one used to fail with a 500.
    The deleted entry keeps its slug, and restoring it gives it back.
    """
    slug = base_slug
    suffix = 1
    while True:
        query = select(KnowledgeEntry.id).where(
            KnowledgeEntry.workspace_id == workspace_id,
            KnowledgeEntry.slug == slug,
        )
        if exclude_id:
            query = query.where(KnowledgeEntry.id != exclude_id)
        if not db.execute(query.limit(1)).scalar_one_or_none():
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
    entry.updated_by = source
    entry.updated_at = datetime.now(timezone.utc)
    from app.services.public_shares import revoke as revoke_public_shares
    revoke_public_shares(db, "knowledge", [entry.id])
    db.commit()
    return Event(type="workspace.knowledge.deleted", source=source, target="core",
                 payload={"entry_id": entry.id, "slug": entry.slug})


def restore(db: Session, ws_id: str, entry: KnowledgeEntry, viewer, *, source: str) -> Event:
    """Bring a deleted entry back where it was: the restored event.

    Takes the `act` right, as deleting does. Its folder, and any folder above
    it, is made again if it has been deleted or renamed since. It keeps its
    slug: nobody else can take a deleted entry's (unique_slug).
    """
    if entry.status != "deleted":
        raise Refused(404, "Knowledge entry not in the trash")
    if not _may_act(db, viewer, ws_id)(entry):
        raise Refused(403, "No access to this knowledge entry")
    parts = [p for p in (entry.folder_path or "").split("/") if p]
    for i in range(len(parts)):
        make_folder(db, ws_id, "/".join(parts[:i + 1]))
    entry.status = "active"
    entry.updated_by = source
    entry.updated_at = datetime.now(timezone.utc)
    db.commit()
    return Event(type="workspace.knowledge.restored", source=source, target="core",
                 payload={"entry_id": entry.id, "slug": entry.slug, "title": entry.title})


# ---------------------------------------------------------------------------
# Folders: rename (or move) and delete. A folder is its row in
# knowledge_folders plus the folder_path of the entries in it, so both change
# together. Names are compared without letter case, as folder_named does.
# ---------------------------------------------------------------------------

def _under(column, path: str):
    return or_(column == path, column.startswith(path + "/", autoescape=True))


def _existing_folder(db: Session, ws_id: str, value: str) -> str:
    path = folder_path(value)
    found = folder_named(db, ws_id, path) if path else None
    if not found:
        raise Refused(404, "Knowledge folder not found")
    return found


def rename_folder(db: Session, ws_id: str, viewer, *, path: str, new_path: str, source: str):
    """Rename or move a folder with everything in it: (its new path, entries moved, event).

    Refused when another folder has the new name, letter case aside (changing
    only the case of its own name is allowed), when the new place is inside
    the folder itself, when the new parent does not exist, or when the caller
    may not act on every live entry in it, private ones included. Deleted
    entries move too, so a restore puts them back in the renamed folder.
    """
    old = _existing_folder(db, ws_id, path)
    new = folder_path(new_path)
    if not new:
        raise Refused(400, "Enter a folder name")
    if new == old:
        return new, 0, None
    if new.casefold().startswith(old.casefold() + "/"):
        raise Refused(400, "A folder cannot move into itself")
    db.execute(select(Workspace).where(Workspace.id == ws_id).with_for_update()).scalar_one()
    taken = folder_named(db, ws_id, new)
    if taken and taken.casefold() != old.casefold():
        raise Refused(409, f'A folder named "{taken}" already exists')
    require_folder(db, ws_id, new.rpartition("/")[0])

    entries = db.execute(select(KnowledgeEntry).where(
        KnowledgeEntry.workspace_id == ws_id, _under(KnowledgeEntry.folder_path, old))).scalars().all()
    may_act = _may_act(db, viewer, ws_id)
    blocked = sum(1 for e in entries if e.status == "active" and not may_act(e))
    if blocked:
        raise Refused(403, f"You cannot change {blocked} of the entries in this folder")

    folders = db.execute(select(KnowledgeFolder).where(
        KnowledgeFolder.workspace_id == ws_id, _under(KnowledgeFolder.path, old))).scalars().all()
    moved = [new + f.path[len(old):] for f in folders]
    for f in folders:
        db.delete(f)
    db.flush()
    for p in moved:
        db.add(KnowledgeFolder(workspace_id=ws_id, path=p))
    for e in entries:
        e.folder_path = new + e.folder_path[len(old):]
    db.commit()
    count = sum(1 for e in entries if e.status == "active")
    event = Event(type="workspace.knowledge.folder_renamed", source=source, target="core",
                  payload={"path": old, "new_path": new, "count": count})
    return new, count, event


def delete_folder(db: Session, ws_id: str, *, path: str, source: str):
    """Delete an empty folder and the empty folders in it: (its path, event).

    A folder with any live entry in it, at any depth and whoever can see it,
    is refused (409): the entries are deleted one by one first (the founder's
    choice, 2026-11-30). Entries already in the trash keep their folder_path;
    restoring one makes the folder again.
    """
    old = _existing_folder(db, ws_id, path)
    db.execute(select(Workspace).where(Workspace.id == ws_id).with_for_update()).scalar_one()
    live = len(db.execute(select(KnowledgeEntry.id).where(
        KnowledgeEntry.workspace_id == ws_id, KnowledgeEntry.status == "active",
        _under(KnowledgeEntry.folder_path, old))).scalars().all())
    if live:
        raise Refused(409, f"The folder is not empty: it has {live} entries. Delete or move them first.")
    for f in db.execute(select(KnowledgeFolder).where(
            KnowledgeFolder.workspace_id == ws_id, _under(KnowledgeFolder.path, old))).scalars().all():
        db.delete(f)
    db.commit()
    return old, Event(type="workspace.knowledge.folder_deleted", source=source, target="core",
                      payload={"path": old})
