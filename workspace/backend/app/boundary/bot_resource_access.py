"""Authorize access to files and Knowledge on behalf of a bot."""

from typing import Optional

from sqlalchemy import select

from app.services.access_model import Principal, agent_usable_by, explain, resource_for_file, resource_for_knowledge
from app.services.event_store import EventStore, ReceiptId, Service


def bot_resource_access(db, workspace_id: str, agent_name: str, owner_email: Optional[str], resource_for=resource_for_knowledge):
    """Return the bot principal and its access check for the selected resource type.

    A shared bot cannot use access inherited from its owner.
    """
    wid = str(workspace_id)
    bot = Principal("agent", agent_name=agent_name, owner_email=(owner_email or "").strip().lower() or None, workspace_id=wid)
    usable = agent_usable_by(db, wid, [agent_name]).get(agent_name) or {}
    shared = bool(usable.get("everyone") or usable.get("groups") or usable.get("people") or usable.get("agents"))

    def may(entry, right: str) -> bool:
        why = explain(db, bot, resource_for(entry), right, wid)
        return why.allowed and not (shared and why.reason == "inherited_from_owner")

    return bot, may


def bot_file_access(db, cfg, owner_email: Optional[str]):
    return bot_resource_access(db, str(cfg.workspace_id), cfg.agent_name, owner_email, resource_for=resource_for_file)


def _wake_message(db, workspace_id, fields: dict) -> Optional[dict]:
    """The wake's message as the attachment helpers read an event."""
    row = EventStore(db, workspace_id, Service()).get_events(ReceiptId(fields["e"])).get(fields["e"]) if fields.get("e") else None
    if row is None:
        return None
    return {"id": row.id, "source": row.source, "target": row.target, "payload": row.payload or {},
            "timestamp": row.timestamp}


def message_files(db, cfg, fields: dict) -> list:
    from app.services.message_attachments import readable_attachments
    event = _wake_message(db, cfg.workspace_id, fields)
    return readable_attachments(db, cfg.workspace_id, event) if event else []


def _unseen(db, cfg, channel, reader: Optional[str], record) -> Optional[str]:
    """Why some who read the post could not open the file, or None.

    The web attaches only a file it uploads at that moment into the room,
    which therefore has the room's own readers; it has no rule for an older
    file seen by fewer people, so such a file is refused rather than shown to
    some readers as a broken attachment. `channel` is the room, or None for a
    direct message, whose one reader is `reader` (the source it answers).
    """
    from app.models import Workspace
    from app.services.access_model import (
        Principal, can_read_file, channel_participant_emails, file_metadata_many, resource_for_channel,
        role_for_email,
    )
    from app.services.message_attachments import resolve_sender
    wid = str(cfg.workspace_id)
    name = record.filename.rsplit("/", 1)[-1]
    bot = Principal("agent", agent_name=cfg.agent_name, workspace_id=wid)
    if file_metadata_many(db, wid, bot, [record])[record.id]["effective_visibility"] == "public":
        return None
    if channel is None:
        person = resolve_sender(db, wid, reader or "")
        if person is not None and can_read_file(db, wid, person, record):
            return None
        return f"{name} is not shared with the person you answer, so they could not open it."
    if resource_for_channel(channel).visibility == "public":
        return (f"{name} is not public, and everyone in the team reads this room. Save it into this room "
                "(workspace_upload_file in this room, visibility left out) or as public, and attach that.")
    workspace = db.get(Workspace, wid)
    emails = set(channel_participant_emails(db, channel)) | ({channel.owner_email.strip().lower()}
                                                             if (channel.owner_email or "").strip() else set())
    unseen = [e for e in emails
              if not can_read_file(db, wid, Principal("human", email=e, role=role_for_email(db, workspace, e),
                                                      workspace_id=wid), record)]
    if not unseen:
        return None
    return (f"{name} is seen by fewer people than this room: {len(unseen)} of its people could not open it. "
            "Save it into this room (workspace_upload_file in this room, visibility left out) and attach that.")


def attachments_for_post(db, cfg, owner_email: Optional[str], channel, reader: Optional[str], wanted) -> list:
    """The `files` of a post, as a person's message carries them (the web's
    use-chat-send.ts: fileId, filename, contentType, url), or files_write.Refused.

    Each is found in Files by file_id or path with the bot's rights, as
    workspace_read_file finds it: one it may not read is answered as one that
    is not there. The web's size limit holds, and every reader of the post
    (`channel` and `reader` as for _unseen) must be able to open it.
    """
    from app.config import config
    from app.services import files_write as fw
    from app.services.bot_files import find_file

    if wanted is None:
        return []
    if not isinstance(wanted, list) or not all(isinstance(w, str) and w.strip() for w in wanted):
        raise fw.Refused(400, "files is a list of file_ids or paths in Files.")
    _, may = bot_file_access(db, cfg, owner_email)
    out = []
    for given in (w.strip() for w in wanted):
        record = find_file(db, cfg, given, None)
        if record is None or not may(record, "read"):
            record = find_file(db, cfg, None, given)
            if record is None or not may(record, "read"):
                record = None
        if record is None:
            raise fw.Refused(404, f'No file "{given}" in Files that you may read.')
        if any(a["fileId"] == record.id for a in out):
            continue
        if (record.size or 0) > config.MAX_FILE_SIZE:
            raise fw.Refused(400, f"{record.filename}: {fw.too_large_message()}")
        problem = _unseen(db, cfg, channel, reader, record)
        if problem:
            raise fw.Refused(403, problem)
        out.append({"fileId": record.id, "filename": record.filename,
                    "contentType": record.content_type or "application/octet-stream",
                    "url": f"/v1/files/{record.id}"})
    return out


def _owner_of(db, workspace_id: str, agent_name: str) -> Optional[str]:
    from app.models import WorkspaceMember
    m = db.execute(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == str(workspace_id), WorkspaceMember.agent_name == agent_name,
    )).scalar_one_or_none()
    return (m.owner_email or "").strip().lower() or None if m else None


def knowledge_reader(db, workspace_id: str, agent_name: str, owner_email: Optional[str]):
    _, may = bot_resource_access(db, workspace_id, agent_name, owner_email)
    return lambda entry: may(entry, "read")


def wake_knowledge_reader(db, workspace_id: str, agent_name: str):
    return knowledge_reader(db, workspace_id, agent_name, _owner_of(db, workspace_id, agent_name))
