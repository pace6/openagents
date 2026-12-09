"""Bind guest-link reads and settings to the current request session."""

from contextlib import contextmanager

from app.boundary.conversations import conversation_reads
from app.business.guest_links import GuestLinkDescription, GuestLinkReads


def bind_guest_link_operations(posting, links, details, settings, open_scope):
    global _binding
    _binding = posting, links, details, settings, open_scope


@contextmanager
def guest_link_reads(db):
    posting, links, details, _, open_scope = _binding

    def read_room(workspace, request):
        with conversation_reads(db, workspace) as reads:
            return reads.read_room(request)

    with open_scope(db, ""):
        yield GuestLinkReads(posting.open_link, links, details, read_room)


@contextmanager
def guest_link_settings(db, workspace):
    _, _, _, settings, open_scope = _binding
    with open_scope(db, workspace):
        yield settings


def serialize_description(description: GuestLinkDescription) -> dict:
    link, facts, guest = description.link, description.facts, description.guest
    return {
        "thread": {"name": link.room, "title": facts.room_title},
        "workspace": {"name": description.workspace_name},
        "owner": {"name": description.owner_name},
        "agents": [{**agent, "mine": agent["name"] in facts.guest_agents} for agent in facts.agents],
        "expiresAt": facts.expires_at.isoformat() if facts.expires_at else None,
        "canPost": link.can_post,
        "approvalMode": link.approval_mode,
        "access": link.access,
        "allowGuestAgents": description.allow_guest_agents,
        "pinnedArtifact": facts.pinned_artifact,
        "guest": {"id": guest.id, "name": guest.name} if guest else None,
    }
