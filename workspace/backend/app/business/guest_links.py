"""Read a shared conversation and manage its guest link."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol, TypedDict

from app.business.conversations import GuestHistory, Message, Page, RoomHistory, UnitOfWork, UnknownHistoryCursor
from app.business.guest_posting import Guest, GuestLink, GuestLinks, Person

GUEST_DOMAIN = "guest.invalid"
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_INVITES = 200
ACCESS_MODES = ("link", "invited")
APPROVAL_MODES = ("none", "owner", "off")

# Only these fields are meant for guests. Routing traces and sender addresses stay in the Workspace.
_PUBLIC_METADATA = ("share_seed", "share_seed_kind", "share_owner", "share_request", "share_request_update",
                    "share_released_from", "guest", "client_key", "reply_to", "in_reply_to",
                    "message_kind", "attachments", "task_id", "run_id")
_PUBLIC_PAYLOAD = ("content", "message_type", "sender_name", "sender_display_name", "sender_type", "attachments",
                   "reply_to", "quote", "status", "progress", "title")
_HOME_PATH = re.compile(r"(?:/home/|/Users/|[A-Za-z]:\\Users\\)[^/\\\s`'\")]+")
_CLI_ERROR = re.compile(r"(?m)^\s*(?:API Error:|Claude error:|Error processing message:)")


def is_guest_source(source: str | None) -> bool:
    return bool(source) and source.startswith("human:") and source.lower().endswith("@" + GUEST_DOMAIN)


def public_message(message: Message) -> Message:
    """Expose the shared-room transcript without private member or agent details."""
    source = message.source or ""
    if source.startswith("human:") and not is_guest_source(source):
        source = "human:member"
    payload = {name: message.payload[name] for name in _PUBLIC_PAYLOAD if name in (message.payload or {})}
    if source.startswith("openagents:") and isinstance(payload.get("content"), str):
        content = _HOME_PATH.sub("~", payload["content"])
        if _CLI_ERROR.search(content):
            content = _CLI_ERROR.split(content)[0].rstrip() or "The agent couldn't finish this request."
        payload["content"] = content
    metadata = {name: message.metadata[name] for name in _PUBLIC_METADATA if name in (message.metadata or {})}
    return replace(message, source=source, payload=payload, metadata=metadata)


class LinkError(Exception):
    """A refusal to show the caller, with its HTTP status."""

    def __init__(self, status: int, message: str, data=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.data = data


def parse_expiry(raw: str | None, now: Callable[[], datetime]) -> datetime | None:
    if raw in (None, "", "never"):
        return None
    try:
        deadline = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError as exc:
        raise LinkError(400, "link_expires_at must be an ISO-8601 timestamp, or null for never") from exc
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    if deadline <= now():
        raise LinkError(400, "link_expires_at must be in the future")
    return deadline


def normalize_emails(raw: Sequence[str] | None) -> list[str]:
    emails = []
    for value in raw or ():
        email = str(value or "").strip().lower()
        if not email:
            continue
        if not _EMAIL.match(email) or email.endswith("@" + GUEST_DOMAIN):
            raise LinkError(400, f"Not an email address: {email}")
        if email not in emails:
            emails.append(email)
    return emails


@dataclass(frozen=True)
class GuestLinkDescriptionFacts:
    room_title: str | None
    workspace_name: str
    share_workspace: bool
    owner_name: str | None
    expires_at: datetime | None
    allow_guest_agents: bool
    agents: tuple[dict, ...]
    guest_agents: frozenset[str]
    pinned_artifact: dict | None


class GuestLinkDetails(Protocol):
    # [DRIVEN-PORT]: GuestLinkDetails.describe_facts(link, guest)
    def describe_facts(self, link: GuestLink, guest: Guest | None) -> GuestLinkDescriptionFacts:
        """Concept: the shared room's presentation, roster, guest-owned agents and pinned artifact.
        Contract: reads presentation facts from the live link, its room and Workspace: the room's title,
        the Workspace's name and whether it is a share Workspace, the owner's name, the expiry, whether
        guest agents are allowed, the room's agents, the agents the guest owns and the pinned artifact. No
        lock.
        Not guaranteed: that the room or its artifact stays live.
        """


@dataclass(frozen=True)
class GuestLinkDescription:
    link: GuestLink
    facts: GuestLinkDescriptionFacts
    workspace_name: str
    owner_name: str
    allow_guest_agents: bool
    guest: Guest | None


@dataclass(frozen=True)
class GuestMessagePage:
    messages: list[Message]
    has_more: bool


def room_message_page(
    read_room: Callable[[RoomHistory], Page], room: str, before: str | None, after: str | None, limit: int,
) -> GuestMessagePage:
    limit = max(1, min(int(limit or 100), 200))
    if after and before:
        raise LinkError(400, "Use either 'after' or 'before', not both")
    try:
        rows = read_room(RoomHistory(room, GuestHistory(limit + 1, after, before))).rows
    except UnknownHistoryCursor as exc:
        raise LinkError(400, str(exc)) from exc
    page = rows[:limit]
    if not after:
        page.reverse()
    return GuestMessagePage(page, len(rows) > limit)


class GuestLinkReads:
    def __init__(
        self, open_link: Callable[[str, Person], GuestLink], links: GuestLinks, details: GuestLinkDetails,
        read_room: Callable[[str, RoomHistory], Page],
    ):
        self.open_link = open_link
        self.links = links
        self.details = details
        self.read_room = read_room

    def describe(self, token: str, person: Person, session: str | None) -> GuestLinkDescription:
        """Describe the admitted link and, if known, its already saved guest. It uses the same link and
        invitation checks as posting, may open a read-only link and never registers a guest."""
        link = self.open_link(token, person)
        guest = self.links.guest(link, session)
        if guest is not None and guest.removed:
            guest = None
        if guest is None and link.access == "invited" and (email := person()):
            candidate = self.links.invited_guest(link, email)
            if candidate is not None and candidate.saved and not candidate.removed:
                guest = candidate
        facts = self.details.describe_facts(link, guest)
        workspace_name = facts.workspace_name if facts.share_workspace else f"Shared by {facts.owner_name or 'the owner'}"
        return GuestLinkDescription(
            link, facts, workspace_name, facts.owner_name or "Owner", facts.allow_guest_agents and link.can_post, guest,
        )

    def messages(self, token: str, person: Person, before: str | None, after: str | None, limit: int) -> GuestMessagePage:
        """After link admission (as `describe` admits it), return a page of the one room's ordered
        messages, with a single cursor, projecting only public fields. The owner's view of the room keeps its
        owner check and reads the same projection."""
        link = self.open_link(token, person)
        return room_message_page(lambda request: self.read_room(link.workspace, request), link.room, before, after, limit)


class LinkChanges(TypedDict, total=False):
    expires_at: str | None
    approval_mode: str | None
    can_post: bool | None
    access: str | None
    allow_guest_agents: bool | None


@dataclass(frozen=True)
class LinkInvitationFacts:
    token: str
    owner_name: str | None
    access: str
    emails: tuple[str, ...]


@dataclass(frozen=True)
class SavedGuestLink:
    id: str
    channel_name: str
    token: str
    can_post: bool
    approval_mode: str
    access: str
    allow_guest_agents: bool
    invited_emails: tuple[str, ...]
    expires_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime | None


class GuestLinkSettingsStore(Protocol):
    # [DRIVEN-PORT]: GuestLinkSettingsStore.owned(workspace, link)
    def owned(self, workspace: str, link: str) -> LinkInvitationFacts:
        """Concept: settings and invitations on a Workspace's guest link.
        Contract: reads the Workspace's unrevoked link, with its token, owner name, access and invitees, or
        reports that it was not found (LinkError 404).
        """

    # [DRIVEN-PORT]: GuestLinkSettingsStore.save(link, field, value)
    def save(
        self, link: str, field: str, value: datetime | bool | str | list[str] | None,
    ) -> Callable[[], SavedGuestLink]:
        """Concept: settings and invitations on a Workspace's guest link.
        Contract: stages one change on the link and gives the caller a read of the same row for after
        commit.
        Not guaranteed: that the staged change commits.
        """

    # [DRIVEN-PORT]: GuestLinkSettingsStore.invite_title(workspace, link)
    def invite_title(self, workspace: str, link: str) -> str:
        """Concept: settings and invitations on a Workspace's guest link.
        Contract: reads the shared room's title after the invitations have been saved, for the mail, or a
        default title when the room is not found.
        """

    # [DRIVEN-PORT]: GuestLinkSettingsStore.revoke_invited_guest(link, email)
    def revoke_invited_guest(self, link: str, email: str) -> None:
        """Concept: settings and invitations on a Workspace's guest link.
        Contract: stages revocation of the link's unrevoked guests with this email.
        Not guaranteed: that the staged change commits.
        """


class GuestInviteMail(Protocol):
    # [DRIVEN-PORT]: GuestInviteMail.send(token, title, inviter, emails)
    def send(self, token: str, title: str, inviter: str, emails: list[str]) -> None:
        """Concept: email to newly invited guests.
        Contract: sends each new invitation for the saved link independently and logs recipient failures.
        Not guaranteed: that the invitation email arrives.
        """


class GuestLinkSettings:
    def __init__(
        self, store: GuestLinkSettingsStore, mail: GuestInviteMail, work: UnitOfWork,
        now: Callable[[], datetime],
    ):
        self.store = store
        self.mail = mail
        self.work = work
        self.now = now

    def update(self, workspace: str, link: str, changes: LinkChanges) -> SavedGuestLink:
        """Apply only the supplied settings, in expiry, approval, posting, access and guest-agent order,
        committing each accepted field."""
        saved = None
        for field in ("expires_at", "approval_mode", "can_post", "access", "allow_guest_agents"):
            if field not in changes:
                continue
            raw = changes[field]
            if field == "approval_mode" and raw not in APPROVAL_MODES:
                raise LinkError(400, "approval_mode must be 'none' or 'owner'")
            if field == "access" and raw not in ACCESS_MODES:
                raise LinkError(400, "access must be 'link' or 'invited'")
            self.store.owned(workspace, link)
            if field == "expires_at":
                value = parse_expiry(raw, self.now)
            elif field in ("can_post", "allow_guest_agents"):
                value = bool(raw)
            else:
                value = raw
            saved = self._save(link, field, value)
        if saved is None:
            raise LinkError(400, "Nothing to change")
        return saved()

    def invites(self, workspace: str, link: str) -> LinkInvitationFacts:
        """Read the saved access mode and invitations without changing the link."""
        return self.store.owned(workspace, link)

    def invite(
        self, inviter: str | None, workspace: str, link: str, addresses: list[str],
    ) -> tuple[SavedGuestLink, list[str]]:
        """Commit the new invitations before sending mail to their recipients."""
        existing = self.store.owned(workspace, link)
        current = [email.lower() for email in existing.emails]
        added = [email for email in normalize_emails(addresses) if email not in current]
        if len(current) + len(added) > MAX_INVITES:
            raise LinkError(400, f"At most {MAX_INVITES} people per jam")
        saved = self._save(link, "invited_emails", current + added)
        title = self.store.invite_title(workspace, link)
        self.mail.send(existing.token, title, inviter or existing.owner_name or "Someone", added)
        return saved(), added

    def uninvite(self, workspace: str, link: str, address: str) -> SavedGuestLink:
        """Remove the invitation and revoke that guest's sessions in one commit."""
        existing = self.store.owned(workspace, link)
        email = (address or "").strip().lower()
        self.work.open()
        saved = self.store.save(link, "invited_emails", [item for item in existing.emails if item.lower() != email])
        self.store.revoke_invited_guest(link, email)
        self.work.write()
        self.work.commit()
        return saved()

    def _save(self, link, field, value):
        self.work.open()
        saved = self.store.save(link, field, value)
        self.work.write()
        self.work.commit()
        return saved
