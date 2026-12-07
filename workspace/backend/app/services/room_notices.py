"""Stage a room notice with the post it explains."""

import logging

from sqlalchemy import select

logger = logging.getLogger(__name__)


def stage_system_notice(db, workspace, channel_name: str, content: str, notice: str, *, message_id: str) -> None:
    """Stage a quiet system message in the transaction of the triggering post."""
    import time as _time
    import uuid as _uuid

    from app.models import EventRecord

    ev_id = str(_uuid.uuid4())
    ts = int(_time.time() * 1000)
    target = f"channel/{channel_name}"
    payload = {
        "content": content,
        "message_type": "chat",
        "sender_type": "system",
        "sender_name": "System",
    }
    metadata = {"target_agents": ["__no_response__"], "system_notice": notice}
    try:
        record = EventRecord(
            id=ev_id, network_id=workspace.id, type="workspace.message.posted",
            source="system:workspace", target=target, payload=payload,
            metadata_=metadata, timestamp=ts, visibility="channel",
        )
        db.add(record)
        db.flush()
        # The append orders this notice after the triggering message before publication.
        db.info.setdefault("message_notices", {}).setdefault(message_id, []).append(record)
    except Exception:
        logger.exception("Could not persist room notice")


def blocked_notice_text(db, workspace, channel, member):
    from app.models import User
    from app.services.guest_notices import guest_blocked_text
    guest_text = guest_blocked_text(db, workspace, channel, member)
    if guest_text:
        return guest_text
    owner = (member.owner_email or "").strip().lower()
    person = db.execute(select(User).where(User.email == owner)).scalar_one_or_none() if owner else None
    owner_label = (person.display_name if person else None) or owner or "the agent's owner"
    return (f"Your message was posted, but {member.display_name or member.agent_name} wasn’t asked to work. "
            f"Ask {owner_label} to enable sharing or require approval in this thread’s settings.")


def blocked_notice(db, workspace, channel, member, *, message_id):
    stage_system_notice(db, workspace, channel.name, blocked_notice_text(db, workspace, channel, member),
                        notice="agent_access_required", message_id=message_id)
