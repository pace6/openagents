"""Describe why a shared room's agent could not take a guest request."""

from sqlalchemy import select

from app.models import ThreadGuestLink
from app.services.guest_identity import GUEST_CAPABILITY


def guest_blocked_text(db, workspace, channel, member):
    link = db.execute(select(ThreadGuestLink).where(
        ThreadGuestLink.workspace_id == str(workspace.id),
        ThreadGuestLink.channel_name == channel.name,
    ).order_by(ThreadGuestLink.created_at.desc()).limit(1)).scalar_one_or_none()
    if link is None:
        return None
    name = member.display_name or member.agent_name
    owner = link.owner_name or "The person who shared it"
    if (link.approval_mode or "none") == "off":
        return f"{owner} doesn't let guests ask {name}. Your message was posted as a comment."
    if (getattr(member, "capabilities", None) is None and getattr(member, "last_heartbeat", None) is None
            and (getattr(member, "status", None) or "offline") != "online"):
        # A never-connected agent needs starting, regardless of launcher version.
        return (f"Your message was posted, but {name} hasn't connected yet. "
                f"{owner} needs to start it on their computer.")
    if GUEST_CAPABILITY not in (getattr(member, "capabilities", None) or []):
        return (f"Your message was posted, but {name} can't take requests from guests yet. "
                f"{owner} needs to update the OpenAgents launcher on their computer.")
    return f"Your message was posted, but {name} wasn't asked to work."
