"""Named bridges between Files and the modules whose state a file change touches.

- Files to Sharing: a file's public links follow its delete, trash and replace, staged in
  Files' unit of work. A replace points the newest link of the replaced files at the new
  file and revokes their other links through Sharing's staging port.
- Room to Files: a renamed room's folder takes the room's new title, staged in Room's unit
  of work. The bridge swallows an exception the follow raises; a failed write still leaves
  the transaction unusable, so the rename then fails with it.
"""

import logging
from sqlalchemy import select

from app.business.public_shares import PublicLinkStaging
from app.models import FileRecord
from app.services.chat_folders import CHAT, _free, _holds, _room, _room_folder_now, segment

logger = logging.getLogger(__name__)


class PostgresFileLinks:
    def __init__(self, links: PublicLinkStaging):
        self.links = links

    def revoke(self, file_ids):
        self.links.stage_revocation("file", file_ids)

    def move(self, old_ids, new_id):
        self.links.stage_file_relocation(old_ids, new_id)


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
