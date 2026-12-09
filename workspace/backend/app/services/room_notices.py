"""Resolve the existing explanation for a blocked Room recipient."""

from sqlalchemy import select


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
