"""Where a file sent in a chat lands in Files (pixel-team #151).

A file sent in a room or a one-to-one chat goes to
`chat/<room or chat>/<YYYY-MM-DD>/<its own name>`, so it is found where it
was sent and on the day it was sent; one from no chat goes to
`people/<email>/<YYYY-MM-DD>/`. The day is Bangkok's. A room's folder is the
room's title, and follows it when the room is renamed; a one-to-one chat's
is both names, "<a> กับ <b>", the same folder for both sides. A name a
folder already has keeps it: the file gets "(2)".

Only the path is chosen here; who may read the file is unchanged (the room's
people, or the chat's two sides through their grants).
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import select

from app.models import FileRecord, WorkspaceCollaborator, WorkspaceMember
from app.services import files_write as fw
from app.services.chat_folders import (  # noqa: F401  (day, follow_room_title: used by callers)
    CHAT, _free, _holds, day, follow_room_title, room_folder, segment,
)
from app.services.personal_files import personal_folder

logger = logging.getLogger(__name__)


def _name(db, workspace_id: str, address: str) -> str:
    from app.services.push import sender_fields
    return sender_fields(db, workspace_id, address).get("sender_name") or address.split(":", 1)[-1]


def dm_folder(db, workspace_id: str, one: str, other: str) -> str:
    """`chat/<a> กับ <b>` for the chat between two addresses (`human:<email>`,
    `openagents:<bot>`), in the same order whichever side asks."""
    workspace_id = str(workspace_id)
    a, b = sorted([one, other])
    base = segment(f"{_name(db, workspace_id, a)} กับ {_name(db, workspace_id, b)}", "แชท")
    return _free(base, lambda f: _holds(db, workspace_id, f, rooms_only=True))


def dm_address(db, workspace_id: str, value: Optional[str]) -> Optional[str]:
    """The other side of a one-to-one chat as an address, if it is someone in
    the team: `human:<email>`, `openagents:<bot>`, or a bare email."""
    value = (value or "").strip()
    if not value:
        return None
    if value.startswith("openagents:"):
        bot = value.removeprefix("openagents:")
        found = db.execute(select(WorkspaceMember.agent_name).where(
            WorkspaceMember.workspace_id == str(workspace_id), WorkspaceMember.agent_name == bot)).first()
        return value if found else None
    email = value.removeprefix("human:").strip().lower()
    if "@" not in email:
        return None
    found = db.execute(select(WorkspaceCollaborator.email).where(
        WorkspaceCollaborator.workspace_id == str(workspace_id), WorkspaceCollaborator.email == email)).first()
    return f"human:{email}" if found else None


def default_folder(db, workspace_id: str, *, room: Optional[str] = None, dm: Optional[tuple] = None,
                   person: Optional[str] = None) -> Optional[str]:
    """Where a file with no folder of its own goes: the room's or the chat's
    folder for the day, else the person's."""
    if room:
        folder = room_folder(db, workspace_id, room)
        if folder:
            return f"{folder}/{day()}"
    if dm:
        return f"{dm_folder(db, workspace_id, *dm)}/{day()}"
    folder = personal_folder(person)
    return f"{folder}/{day()}" if folder else None


def free_path(db, workspace_id: str, folder: str, name: str) -> str:
    """`folder/name`, or "name (2)" when that is taken."""
    taken = set(db.execute(select(FileRecord.filename).where(
        FileRecord.workspace_id == str(workspace_id),
        FileRecord.status == "active",
        FileRecord.filename.startswith(f"{folder}/", autoescape=True),
    )).scalars().all())
    return fw.next_free_name(taken, folder, name)
