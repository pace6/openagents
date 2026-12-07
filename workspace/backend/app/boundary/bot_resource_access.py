"""Authorize access to files and Knowledge on behalf of a bot."""

from typing import Optional

from sqlalchemy import select

from app.services.access_model import Principal, agent_usable_by, explain, resource_for_knowledge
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
    """The bot and `may(record, right)` on Files, as Files decides them (business/files.py)."""
    from app.boundary.files import bot_file_rights
    return bot_file_rights(db, str(cfg.workspace_id), cfg.agent_name, owner_email)


def _wake_message(db, workspace_id, fields: dict) -> Optional[dict]:
    """The wake's message as the attachment helpers read an event."""
    row = EventStore(db, workspace_id, Service()).get_events(ReceiptId(fields["e"])).get(fields["e"]) if fields.get("e") else None
    if row is None:
        return None
    return {"id": row.id, "source": row.source, "target": row.target, "payload": row.payload or {},
            "timestamp": row.timestamp}


def opened_message_files(db, cfg, fields: dict) -> list:
    """The wake message's attached files, opened for the bot: `.file`, `.name` and `.load()`."""
    from app.services.message_attachments import opened_attachments
    event = _wake_message(db, cfg.workspace_id, fields)
    return opened_attachments(db, cfg.workspace_id, event) if event else []


def message_files(db, cfg, fields: dict) -> list:
    """(record, the name it was sent as) of each of the wake message's attached files."""
    return [(found.file, found.name) for found in opened_message_files(db, cfg, fields)]


def attachments_for_post(db, cfg, owner_email: Optional[str], channel, reader: Optional[str], wanted) -> list:
    """The `files` of a post, as a person's message carries them (the web's
    use-chat-send.ts: fileId, filename, contentType, url), or files_write.Refused.

    `channel` is the room, or None for a direct message, whose one reader is
    `reader` (the source it answers). Files decides (business/files.py).
    """
    from app.boundary.files import bot_post_attachments
    return bot_post_attachments(db, str(cfg.workspace_id), cfg.agent_name, owner_email, channel, reader, wanted)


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
