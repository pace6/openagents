"""Read an existing guest-agent credential and restrict its event."""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Channel, ChannelMember, Node, ThreadGuest, ThreadGuestLink, WorkspaceMember
from app.services.guest_identity import is_guest_email


def guest_agent_id(email: str | None) -> str | None:
    local = (email or "").strip().lower().split("@", 1)[0]
    return local[len("guest-"):] if is_guest_email(email) and local.startswith("guest-") else None


def guest_agent_live(db: Session, workspace_id, channel_name: str, member: WorkspaceMember | None) -> bool:
    if member is None or member.status == "removed":
        return False
    gid = guest_agent_id(member.owner_email)
    guest = db.get(ThreadGuest, gid) if gid else None
    if guest is None or guest.revoked_at is not None:
        return False
    link = db.get(ThreadGuestLink, guest.link_id)
    if (link is None or link.revoked_at is not None or str(link.workspace_id) != str(workspace_id)
            or link.channel_name != channel_name or not link.can_post or not link.allow_guest_agents):
        return False
    expires_at = link.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            return False
    channel = db.execute(select(Channel).where(
        Channel.workspace_id == str(workspace_id), Channel.name == channel_name)).scalar_one_or_none()
    return channel is not None and db.get(ChannelMember, (channel.id, member.agent_name)) is not None


def scoped_node(db: Session, workspace_id, token: str | None) -> Node | None:
    if not token or len(token) > 256:
        return None
    node = db.execute(select(Node).where(Node.token == token, Node.workspace_id == str(workspace_id),
                                         Node.scope_channel.isnot(None))).scalar_one_or_none()
    if node is None:
        return None
    member = db.get(WorkspaceMember, (str(workspace_id), node.scope_agent))
    return node if guest_agent_live(db, workspace_id, node.scope_channel, member) else None


def scoped_event_allowed(node: Node, event) -> bool:
    agent = node.scope_agent
    if event.source != f"openagents:{agent}":
        return False
    payload = event.payload or {}
    if event.type in ("network.agent.join", "network.agent.leave", "network.ping"):
        return payload.get("agent_name") == agent
    if event.type == "workspace.message.posted":
        return event.target == f"channel/{node.scope_channel}" and (event.visibility or "") != "direct"
    return False


SAFE_POST_METADATA = frozenset({"agent_mode", "stop_notice", "status_kind", "model", "todos", "session_id", "client_key"})
SAFE_POST_PAYLOAD_DROP = ("attachments", "acting_for", "mentions", "target_agents", "sender_email", "requester_email")


def sanitize_scoped_post(event) -> None:
    """Make a guest agent's post a plain reply without borrowed identity."""
    if event.type != "workspace.message.posted":
        return
    meta = {k: v for k, v in (event.metadata or {}).items() if k in SAFE_POST_METADATA}
    meta["target_agents"] = ["__no_response__"]
    event.metadata = meta
    payload = dict(event.payload or {})
    for key in SAFE_POST_PAYLOAD_DROP:
        payload.pop(key, None)
    event.payload = payload
