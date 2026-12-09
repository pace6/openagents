"""Reach Files' bot attachment operations (business/files.py)."""

from typing import Optional

from app.services.event_store import EventStore, ReceiptId, Service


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
    use-chat-send.ts: fileId, filename, contentType, url), or FileRejected (business/files.py).

    `channel` is the room, or None for a direct message, whose one reader is
    `reader` (the source it answers). Files decides (business/files.py).
    """
    from app.boundary.files import bot_post_attachments
    return bot_post_attachments(db, str(cfg.workspace_id), cfg.agent_name, owner_email, channel, reader, wanted)
