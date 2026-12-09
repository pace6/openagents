"""PostgreSQL adapters for guest links, settings and posts."""

import hashlib
import logging
import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import or_, select, update

from app.business.guest_links import GuestLinkDescriptionFacts, LinkError, LinkInvitationFacts, SavedGuestLink
from app.business.guest_posting import BudgetCheck, FullBudget, Guest, GuestLink
from app.business.guest_requests import GuestRequestDetails, HeldGuestRequest, guest_request_notice
from app.infrastructure.postgres.conversations import _message, _scope_state
from app.models import Channel, ThreadGuest, ThreadGuestLink, ThreadGuestRequest, Workspace, WorkspaceMember
from app.services.event_store import EventStore, ReceiptId, Service
from app.services.guest_identity import GUEST_DOMAIN
from app.services.guest_request_rows import pending_guest_requests

MAX_SESSION_CHARS = 128
# The logger today's notice used, so its warnings keep their name.
logger = logging.getLogger("app.services.guest_links")


def _db():
    return _scope_state.get().store.db


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _address(guest_id: str) -> str:
    return f"guest-{guest_id}@{GUEST_DOMAIN}"


def _guest(row: ThreadGuest) -> Guest:
    return Guest(row.id, row.display_name, _address(row.id), row.revoked_at is not None, True, row.email)


class PostgresGuestLinks:
    def live(self, token):
        db = _db()
        link = db.execute(select(ThreadGuestLink).where(ThreadGuestLink.token == token)).scalar_one_or_none()
        if link is None:
            return None
        revoked = link.revoked_at is not None
        # Read in today's order: a revoked link or a missing Workspace stops before the room.
        workspace = None if revoked else db.get(Workspace, link.workspace_id)
        workspace_live = workspace is not None and workspace.status != "deleted"
        expired = workspace_live and link.expires_at is not None and _aware(link.expires_at) <= _now()
        channel = db.execute(select(Channel).where(
            Channel.workspace_id == link.workspace_id, Channel.name == link.channel_name,
        )).scalar_one_or_none() if workspace_live and not expired else None
        return GuestLink(
            id=link.id, workspace=str(link.workspace_id), room=link.channel_name,
            revoked=revoked,
            workspace_live=workspace_live,
            room_live=channel is not None and (channel.status or "active") != "deleted",
            expired=expired,
            access=link.access or "link",
            invited=tuple(email.lower() for email in (link.invited_emails or [])),
            can_post=bool(link.can_post),
            approval_mode=link.approval_mode or "none",
            workspace_token=bool(workspace and workspace.password_hash),
            require_login=bool(workspace and workspace.require_login),
        )

    def owns(self, link, person):
        from app.access import _role_for_email

        db = _db()
        return _role_for_email(db, db.get(Workspace, link.workspace), person) in ("owner", "admin")

    def guest(self, link, session):
        if not session or len(session) > MAX_SESSION_CHARS:
            return None
        row = _db().execute(select(ThreadGuest).where(ThreadGuest.session_hash == _sha(session))).scalar_one_or_none()
        return _guest(row) if row is not None and row.link_id == link.id else None

    def invited_guest(self, link, person):
        # In an invite-only room the account is the identity: one guest per email, on any device.
        row = _db().execute(select(ThreadGuest).where(ThreadGuest.link_id == link.id,
                                                      ThreadGuest.email == person)).scalar_one_or_none()
        if row is not None:
            return _guest(row)
        # Saved with the first charge, as today.
        guest_id = str(uuid.uuid4())
        return Guest(guest_id, person.split("@")[0], _address(guest_id), False, False, person)


def _take_budget(db, model, row_id, per_hour, window, now) -> bool:
    """Count one post against a rolling window; False when it's spent."""
    reset = db.execute(update(model).where(
        model.id == row_id,
        (model.post_window_started_at.is_(None)) | (model.post_window_started_at < now - window),
    ).values(post_window_started_at=now, post_window_count=1))
    if reset.rowcount:
        return True
    took = db.execute(update(model).where(
        model.id == row_id, model.post_window_count < per_hour,
    ).values(post_window_count=model.post_window_count + 1))
    return bool(took.rowcount)


def _budget_available(db, model, row_id, per_hour, window, now) -> bool:
    available = or_(model.post_window_started_at.is_(None), model.post_window_started_at < now - window,
                    model.post_window_count < per_hour)
    return bool(db.scalar(select(available).where(model.id == row_id).with_for_update(key_share=True)))


class PostgresGuestLinkDetails:
    def __init__(self, channel_agents, pinned_for_share):
        self.channel_agents = channel_agents
        self.pinned_for_share = pinned_for_share

    def describe_facts(self, link, guest):
        db = _db()
        row = db.get(ThreadGuestLink, link.id)
        workspace = db.get(Workspace, link.workspace)
        room = db.execute(select(Channel).where(
            Channel.workspace_id == link.workspace, Channel.name == link.room,
        )).scalar_one()
        guest_agents = frozenset(db.execute(select(WorkspaceMember.agent_name).where(
            WorkspaceMember.workspace_id == link.workspace, WorkspaceMember.status != "removed",
            WorkspaceMember.owner_email == guest.address,
        )).scalars()) if guest else frozenset()
        return GuestLinkDescriptionFacts(
            room.title, workspace.name, bool((workspace.settings or {}).get("openagents_share")),
            row.owner_name, _aware(row.expires_at), bool(row.allow_guest_agents),
            tuple(self.channel_agents(db, workspace, room)), guest_agents, self.pinned_for_share(db, workspace, room),
        )


class PostgresGuestLinkSettingsStore:
    def owned(self, workspace, link):
        row = _db().get(ThreadGuestLink, link)
        if row is None or str(row.workspace_id) != workspace or row.revoked_at is not None:
            raise LinkError(404, "Link not found")
        return LinkInvitationFacts(row.token, row.owner_name, row.access or "link", tuple(row.invited_emails or ()))

    def save(self, link, field, value):
        row = _db().get(ThreadGuestLink, link)
        setattr(row, field, value)

        def saved():
            return SavedGuestLink(
                row.id, row.channel_name, row.token, bool(row.can_post), row.approval_mode or "none",
                row.access or "link", bool(row.allow_guest_agents), tuple(row.invited_emails or ()),
                _aware(row.expires_at), _aware(row.revoked_at), _aware(row.created_at),
            )

        return saved

    def invite_title(self, workspace, link):
        db = _db()
        row = db.get(ThreadGuestLink, link)
        room = db.execute(select(Channel).where(
            Channel.workspace_id == workspace, Channel.name == row.channel_name,
        )).scalar_one_or_none()
        return room.title if room else "a jam"

    def revoke_invited_guest(self, link, email):
        rows = _db().execute(select(ThreadGuest).where(
            ThreadGuest.link_id == link, ThreadGuest.email == email,
        )).scalars()
        for guest in rows:
            if guest.revoked_at is None:
                guest.revoked_at = _now()


class GuestInvitationEmail:
    def __init__(self, send_invites):
        self.send_invites = send_invites

    def send(self, token, title, inviter, emails):
        self.send_invites(token, title, inviter, emails)


class PostgresGuestBudgets:
    def available(self, guest, link, limits):
        db = _db()
        guest_at = _now()
        if guest.saved and not _budget_available(db, ThreadGuest, guest.id, limits.guest_per_hour, limits.window,
                                                 guest_at):
            return BudgetCheck(FullBudget.GUEST, guest_at, guest_at)
        link_at = _now()
        if not _budget_available(db, ThreadGuestLink, link.id, limits.link_per_hour, limits.window, link_at):
            return BudgetCheck(FullBudget.LINK, guest_at, link_at)
        return BudgetCheck(None, guest_at, link_at)

    def charge(self, guest, link, limits, check):
        db = _db()
        if not guest.saved:
            db.add(ThreadGuest(id=guest.id, link_id=link.id, email=guest.email, display_name=guest.name,
                               session_hash=_sha(secrets.token_urlsafe(32)), last_seen_at=_now()))
            db.flush()
        if not _take_budget(db, ThreadGuest, guest.id, limits.guest_per_hour, limits.window, check.guest_at):
            return FullBudget.GUEST
        if not _take_budget(db, ThreadGuestLink, link.id, limits.link_per_hour, limits.window, check.link_at):
            return FullBudget.LINK
        db.get(ThreadGuest, guest.id).last_seen_at = check.link_at
        return None


class PostgresGuestRequests:
    def add(self, request):
        db = _db()
        link = request.link
        db.add(ThreadGuestRequest(id=request.id, link_id=link.id, guest_id=request.guest.id,
                                  event_id=request.message_id))
        _notify_owner_of_request(db, db.get(Workspace, link.workspace), link.room, request.guest.name,
                                 request.content)

    def pending(self, workspace, room):
        return [_held_request(row, workspace, room) for row in pending_guest_requests(_db(), workspace, room)]

    def lock(self, request):
        db = _db()
        row = db.execute(select(ThreadGuestRequest).where(
            ThreadGuestRequest.id == request,
        ).with_for_update()).scalar_one_or_none()
        if row is None:
            return None
        link = db.get(ThreadGuestLink, row.link_id)
        return _held_request(row, str(link.workspace_id) if link else None, link.channel_name if link else None)

    def details(self, workspace, request):
        db = _db()
        guest = db.get(ThreadGuest, request.guest_id)
        original = EventStore(db, workspace, Service()).get_events(ReceiptId(request.message_id)).get(request.message_id)
        return GuestRequestDetails(guest.display_name if guest is not None else None,
                                   _message(original) if original is not None else None)

    def save_decision(self, request, decider):
        row = _db().get(ThreadGuestRequest, request.id)
        row.status = request.status
        row.decided_by = decider
        row.decided_at = request.decided_at

    def save_release(self, request, message_id):
        row = _db().get(ThreadGuestRequest, request)
        row.released_event_id = message_id


def _held_request(row, workspace, room):
    return HeldGuestRequest(row.id, workspace, room, row.guest_id, row.event_id, row.status,
                            _aware(row.created_at), _aware(row.decided_at))


def _notify_owner_of_request(db, workspace, room: str, guest_name: str, content: str) -> None:
    """Tell the person who kept the workspace that a guest request waits (inbox + push).

    An anonymous owner has no inbox; they see the request in their jam.
    """
    draft = guest_request_notice(workspace.creator_email, room, guest_name, content)
    if draft is None:
        return
    try:
        from app.infrastructure.postgres.notifications import stage_notification_in_session

        stage_notification_in_session(db, str(workspace.id), draft)
    except Exception:
        logger.warning("share: could not notify the owner of a guest request", exc_info=True)
