"""Named bridges between Files and the modules whose state a file change touches.

- Files to Sharing: a file's public links follow its delete, trash and replace, staged in
  Files' unit of work. A replace points the newest link of the replaced files at the new
  file and revokes their other links. Sharing/Workspace replaces this bridge with its own port.
- Room to Files: a renamed room's folder takes the room's new title, staged in Room's unit
  of work. The bridge swallows an exception the follow raises; a failed write still leaves
  the transaction unusable, so the rename then fails with it.
"""

import logging
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.infrastructure.postgres.conversations import _scope_state
from app.models import FileRecord, PublicShare
from app.services.chat_folders import CHAT, _free, _holds, _room, _room_folder_now, segment

logger = logging.getLogger(__name__)


def _db():
    return _scope_state.get().store.db


class PostgresFileLinks:
    """Files to Sharing. The revoke is the statement services.public_shares.revoke runs for a file."""

    def revoke(self, file_ids):
        ids = [str(i) for i in file_ids if i]
        if not ids:
            return
        _db().execute(
            update(PublicShare)
            .where(PublicShare.resource_kind == "file", PublicShare.resource_id.in_(ids),
                   PublicShare.revoked_at.is_(None))
            .values(revoked_at=datetime.now(timezone.utc))
        )

    def move(self, old_ids, new_id):
        """The link serves its snapshot, and refreshing it picks up the new file."""
        ids = [str(i) for i in old_ids if i]
        if not ids:
            return
        db = _db()
        links = db.execute(
            select(PublicShare).where(PublicShare.resource_kind == "file", PublicShare.resource_id.in_(ids),
                                      PublicShare.revoked_at.is_(None)).order_by(PublicShare.created_at.desc())
        ).scalars().all()
        # Several records at one path can each have had a link; one file has one.
        for i, link in enumerate(links):
            if i == 0:
                link.resource_id = str(new_id)
            else:
                link.revoked_at = datetime.now(timezone.utc)


def follow_room_folder(db, workspace_id: str, room: str) -> None:
    """Room to Files: after a room's title changed, its folder takes the new title (not committed)."""
    try:
        workspace_id = str(workspace_id)
        channel = _room(db, workspace_id, room)
        now = _room_folder_now(db, workspace_id, room) if channel is not None else None
        if not now:
            return
        base = segment(channel.title, "ห้อง")
        wanted = f"{CHAT}/{base}"
        if now == wanted or (now.startswith(f"{wanted} (") and now.endswith(")")):
            return
        new = _free(base, lambda f: _holds(db, workspace_id, f))
        for record in db.execute(select(FileRecord).where(
                FileRecord.workspace_id == workspace_id, FileRecord.status == "active",
                FileRecord.filename.startswith(f"{now}/", autoescape=True))).scalars():
            record.filename = f"{new}/{record.filename[len(now) + 1:]}"
        db.flush()
    except Exception:
        # Logged and swallowed; a failed write has already made the transaction unusable,
        # so the rename's commit fails with it (test_files_characterization_cross pins a 500).
        logger.exception("chat_files: could not move the folder of room %s", room)
