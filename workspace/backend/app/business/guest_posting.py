"""Guests and the link's owner post in a shared room (OpenAgents Share).

A guest link opens one room of a Workspace. A guest posts there under their
own address; the link's owner posts from the owner's light room. Recipient
routing is the room's ordinary posting (RoomMessages.stage_message); this
module decides who may post, the text, the delivery key, the posting budgets
and the owner's approval hold.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Protocol

from app.business.conversations import AppendedMessage, Message, UnitOfWork
from app.business.message_delivery import check_delivery_fingerprint, delivery_fingerprint, delivery_id
from app.business.room_messages import RoomAddress, RoomMessageStaging, RoomPostMessage
from app.business.room_post_rules import PrivateRoomPostRefused
from app.business.shared_facts import Agents, Messages, Rooms

if TYPE_CHECKING:
    from app.business.guest_requests import GuestRequestDetails, HeldGuestRequest

MAX_MESSAGE_CHARS = 8000
MAX_KEY_CHARS = 128
MAX_TOKEN_CHARS = 128


class FullBudget(Enum):
    """The posting budget that is spent; the guest's is checked first."""
    GUEST = "guest"
    LINK = "link"


Person = Callable[[], str | None]
"""Resolves the signed-in person's email (lowercased, or None when no one is signed in) once, when needed.

A guest-link rule calls it only where today's code reads the signed-in person: the invite check and an
invite-only guest. It is never called for an open link, so no person is resolved where none is today.
"""

_MENTION = re.compile(r"(?<![\w@.])@([\w-]+)")


@dataclass(frozen=True)
class GuestBudgetLimits:
    """Posting budgets. A guest link may be forwarded beyond the people it was
    meant for; these keep a leaked link from flooding the owner's agent."""

    guest_per_hour: int = 60
    link_per_hour: int = 300
    window: timedelta = timedelta(hours=1)


@dataclass(frozen=True)
class GuestLink:
    id: str
    workspace: str
    room: str
    revoked: bool
    workspace_live: bool
    room_live: bool
    expired: bool
    access: str
    invited: tuple[str, ...]
    can_post: bool
    approval_mode: str
    workspace_token: bool
    require_login: bool


@dataclass(frozen=True)
class Guest:
    id: str
    name: str
    address: str
    removed: bool
    saved: bool
    email: str | None = None


@dataclass(frozen=True)
class LinkOwnerRoom:
    """The room a link's owner posts in, in its Workspace."""
    workspace: str
    name: str
    workspace_token: bool
    require_login: bool


@dataclass(frozen=True)
class BudgetCheck:
    full: FullBudget | None
    guest_at: datetime
    link_at: datetime


@dataclass(frozen=True)
class GuestRequest:
    id: str
    link: GuestLink
    guest: Guest
    message_id: str
    content: str


class GuestLinks(Protocol):
    # [DRIVEN-PORT]: GuestLinks.live(token)
    def live(self, token: str) -> GuestLink | None:
        """Concept: a guest link, its Workspace and room, and its guests.
        Contract: returns the link of a token with whether it is revoked, whether its Workspace and room
        are live, whether it has expired, its access, invitees, `can_post`, approval mode, and whether the
        Workspace has a token and requires login; None when no link has the token. It reads the room only
        for a live, unexpired link. No lock.
        Not guaranteed: that the link stays live after the read.
        """

    # [DRIVEN-PORT]: GuestLinks.owns(link, person)
    def owns(self, link: GuestLink, person: str) -> bool:
        """Concept: a guest link, its Workspace and room, and its guests.
        Contract: says whether a signed-in person is an owner or admin of the link's Workspace.
        """

    # [DRIVEN-PORT]: GuestLinks.guest(link, session)
    def guest(self, link: GuestLink, session: str | None) -> Guest | None:
        """Concept: a guest link, its Workspace and room, and its guests.
        Contract: returns the guest of a session on this link, removed or not; None for no session, a
        session that is too long, or a session of another link.
        """

    # [DRIVEN-PORT]: GuestLinks.invited_guest(link, person)
    def invited_guest(self, link: GuestLink, person: str) -> Guest:
        """Concept: a guest link, its Workspace and room, and its guests.
        Contract: returns the signed-in invitee's guest on this link, or a new unsaved one named after the
        email. The unsaved guest is saved with its first charge.
        """


class GuestBudgets(Protocol):
    # [DRIVEN-PORT]: GuestBudgets.available(guest, link, limits)
    def available(self, guest: Guest, link: GuestLink, limits: GuestBudgetLimits) -> BudgetCheck:
        """Concept: a guest's and a link's posts in the last hour.
        Contract: checks the guest's budget (skipped for an unsaved guest), then the link's, each under
        PostgreSQL's `FOR NO KEY UPDATE` row lock, and returns the full budget or none with the times it
        checked.
        Not guaranteed: that a budget checked as available is still available at the charge.
        """

    # [DRIVEN-PORT]: GuestBudgets.charge(guest, link, limits, check)
    def charge(self, guest: Guest, link: GuestLink, limits: GuestBudgetLimits, check: BudgetCheck) -> FullBudget | None:
        """Concept: a guest's and a link's posts in the last hour.
        Contract: saves an unsaved guest, then charges the guest and the link at the check's times, in the
        unit of work: a window older than the hour restarts at 1, otherwise the count rises while under the
        limit. It returns the full budget, or None when charged, and then stamps the guest's last post
        time.
        """


class GuestRequests(Protocol):
    # [DRIVEN-PORT]: GuestRequests.add(request)
    def add(self, request: GuestRequest) -> None:
        """Concept: a guest's request held for the owner.
        Contract: stores the held request and stages a notice to the Workspace's keeper, in the unit of
        work. A failure to stage the notice is logged, not raised.
        Not guaranteed: that a keeper reads the notice.
        """

    # [DRIVEN-PORT]: GuestRequests.pending(workspace, room)
    def pending(self, workspace: str, room: str) -> list[HeldGuestRequest]:
        """Concept: a guest's request held for the owner.
        Contract: reads the room's pending requests.
        """

    # [DRIVEN-PORT]: GuestRequests.lock(request)
    def lock(self, request: str) -> HeldGuestRequest | None:
        """Concept: a guest's request held for the owner.
        Contract: locks a request by id, in any Workspace, until the unit of work ends, and returns it with
        its link's Workspace and room; None when there is none.
        """

    # [DRIVEN-PORT]: GuestRequests.details(workspace, request)
    def details(self, workspace: str, request: HeldGuestRequest) -> GuestRequestDetails:
        """Concept: a guest's request held for the owner.
        Contract: reads the request's guest name and its original message, each None when it is not found.
        """

    # [DRIVEN-PORT]: GuestRequests.save_decision(request, decider)
    def save_decision(self, request: HeldGuestRequest, decider: str) -> None:
        """Concept: a guest's request held for the owner.
        Contract: stages the request's status, decider and decision time in the caller's transaction.
        Not guaranteed: that a room release is accepted.
        """

    # [DRIVEN-PORT]: GuestRequests.save_release(request, message_id)
    def save_release(self, request: str, message_id: str) -> None:
        """Concept: a guest's request held for the owner.
        Contract: stages the id of the released message on the request, in the caller's transaction.
        """


class GuestPostRefused(Exception):
    """A refusal Boundary words with today's status and text."""


class LinkUnavailable(GuestPostRefused): ...
class LinkExpired(GuestPostRefused): ...
class InviteSignInRequired(GuestPostRefused): ...


class NotInvited(GuestPostRefused):
    def __init__(self, person: str):
        super().__init__(person)
        self.person = person


class LinkReadOnly(GuestPostRefused): ...
class GuestRemoved(GuestPostRefused): ...
class GuestSessionEnded(GuestPostRefused): ...
class EmptyMessage(GuestPostRefused): ...
class MessageTooLong(GuestPostRefused): ...
class OtherAgentNamed(GuestPostRefused): ...
class KeyTooLong(GuestPostRefused): ...


class KeyConflict(GuestPostRefused):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class BudgetFull(GuestPostRefused):
    def __init__(self, budget: FullBudget):
        super().__init__(budget)
        self.budget = budget


class NotDelivered(GuestPostRefused): ...


@dataclass(frozen=True)
class SavedReceipt:
    """An earlier post under the same delivery key."""
    message: Message


@dataclass(frozen=True)
class GuestPost:
    """The new post as staged (for the after-commit hooks) and as read back after the commit."""
    posted: AppendedMessage
    current: Message | None
    guest: Guest | None
    content: str


class _Receipt(Exception):
    def __init__(self, message: Message):
        self.message = message


@dataclass(frozen=True)
class _Key:
    key: str
    message_id: str
    fingerprint: str


class GuestPosting:
    def __init__(self, work: UnitOfWork, links: GuestLinks, budgets: GuestBudgets, requests: GuestRequests,
                 messages: Messages, staging: RoomMessageStaging, rooms: Rooms, agents: Agents,
                 limits: GuestBudgetLimits = GuestBudgetLimits()):
        self.work = work
        self.links = links
        self.budgets = budgets
        self.requests = requests
        self.messages = messages
        self.staging = staging
        self.rooms = rooms
        self.agents = agents
        self.limits = limits

    def open_link(self, token: str, person: Person) -> GuestLink:
        """The live link of a token, or why it cannot be used. It runs before any Workspace is chosen;
        `person` resolves the signed-in person once, only for an invite-only link. An unknown, revoked or
        deleted link answers 404 and an expired one 410; on an invite-only link a person who is not signed
        in answers 401, and one who is neither invited nor an owner or admin 403."""
        if not token or len(token) > MAX_TOKEN_CHARS:
            raise LinkUnavailable()
        link = self.links.live(token)
        if link is None or link.revoked or not link.workspace_live:
            raise LinkUnavailable()
        if link.expired:
            raise LinkExpired()
        if not link.room_live:
            raise LinkUnavailable()
        if link.access == "invited":
            email = person()
            if not email:
                raise InviteSignInRequired()
            if email not in link.invited and not self.links.owns(link, email):
                raise NotInvited(email)
        return link

    async def post_as_guest(self, link: GuestLink, session: str | None, person: Person, content: str,
                            key: str | None) -> GuestPost | SavedReceipt:
        """A guest's post, in the link's Workspace. A read-only link answers 403, a removed guest 403 and
        a guest with no session 401; on an invite-only link the signed-in person is the guest. The text must
        be present and at most 8000 characters. An agent's display name is rewritten to its handle, and
        naming an agent of the Workspace that is not in the room answers 403. A keyed post returns the
        saved message for its key, checked before and after the budget check, and echoes its key. A full
        budget answers 429 and the post is never routed; the charge runs inside staging after routing and
        the key claim, so a keyed retry is not charged. In owner-approval mode a post that addresses an
        agent is held, and its request is recorded after the commit. The post answers 502 when the room
        refuses it, or when the Workspace has no token and requires sign-in."""
        if not link.can_post:
            raise LinkReadOnly()
        found = self.links.guest(link, session)
        guest = found if found is not None and not found.removed else None
        if guest is None and link.access == "invited":
            guest = self.links.invited_guest(link, person())
            if guest.removed:
                raise GuestRemoved()
        if guest is None:
            if found is not None:
                raise GuestRemoved()
            raise GuestSessionEnded()
        text = self._text(content)
        room = self.rooms.room(link.room)
        agents = room.agents if room else ()
        text = self._address_by_name(agents, text)
        self._check_mentions(agents, text)

        message = _message(link.workspace, f"human:{guest.address}", link.room, {
            "content": text, "message_type": "chat", "sender_type": "human",
            "sender_name": guest.name, "sender_display_name": f"{guest.name} (guest)",
            "sender_email": guest.address,
        }, {"sender_email": guest.address, "guest": {"id": guest.id, "name": guest.name},
            "guest_link_id": link.id})
        self.work.open()
        try:
            delivery = _delivery_key(message, key)
            if delivery is not None:
                message = _keyed(message, delivery)
                if (saved := self._receipt(delivery)) is not None:
                    self.work.rollback()
                    return SavedReceipt(saved)
            try:
                check = self.budgets.available(guest, link, self.limits)
            except BaseException:
                if (saved := self._later_receipt(delivery)) is not None:
                    self.work.rollback()
                    return SavedReceipt(saved)
                raise
            if (saved := self._later_receipt(delivery)) is not None:
                self.work.rollback()
                return SavedReceipt(saved)
            if check.full is not None:
                raise BudgetFull(check.full)

            def charge():
                self._claim(message.source, delivery)
                full = self.budgets.charge(guest, link, self.limits, check)
                if full is not None:
                    raise BudgetFull(full)

            hold = None
            if link.approval_mode == "owner" and _addressed(agents, text):
                hold = str(uuid.uuid4())
                message.metadata["share_hold"] = hold
                message.metadata["share_request"] = {"id": hold, "status": "pending"}
            posted = await self._stage(message, charge, link.workspace_token, link.require_login)
            self.work.commit()
        except _Receipt as existing:
            self.work.rollback()
            return SavedReceipt(existing.message)
        except BaseException:
            self.work.rollback()
            raise
        if hold is not None:
            self.work.open()
            self.requests.add(GuestRequest(hold, link, guest, posted.message.id, text))
            self.work.write()
            self.work.commit()
        return GuestPost(posted, self.messages.get(posted.message.id), guest, text)

    async def post_as_link_owner(self, room: LinkOwnerRoom, owner_name: str, content: str,
                                 key: str | None) -> GuestPost | SavedReceipt:
        """The link owner's post in the shared room: as `post_as_guest`, with no budget and no hold."""
        text = (content or "").strip()
        if not text or len(text) > MAX_MESSAGE_CHARS:
            raise EmptyMessage()
        current = self.rooms.room(room.name)
        text = self._address_by_name(current.agents if current else (), text)
        message = _message(room.workspace, "human:owner", room.name, {
            "content": text, "message_type": "chat", "sender_type": "human",
            "sender_name": owner_name, "sender_display_name": owner_name,
        }, {"share_owner": True})
        self.work.open()
        try:
            delivery = _delivery_key(message, key)
            if delivery is not None:
                message = _keyed(message, delivery)
                if (saved := self._receipt(delivery)) is not None:
                    self.work.rollback()
                    return SavedReceipt(saved)
            posted = await self._stage(message, lambda: self._claim(message.source, delivery), room.workspace_token,
                                       room.require_login)
            self.work.commit()
        except _Receipt as existing:
            self.work.rollback()
            return SavedReceipt(existing.message)
        except BaseException:
            self.work.rollback()
            raise
        return GuestPost(posted, self.messages.get(posted.message.id), None, text)

    def _text(self, content: str) -> str:
        text = (content or "").strip()
        if not text:
            raise EmptyMessage()
        if len(text) > MAX_MESSAGE_CHARS:
            raise MessageTooLong()
        return text

    def _address_by_name(self, room_agents: tuple[str, ...], content: str) -> str:
        """Turn "@Claude Code …" into "@pr-reviewer …" for this room's agents.

        People address an agent by the name they see; routing matches the
        agent's handle. Longest names first, so "@Claude Code Pro" never half-matches.
        """
        names = {}
        for name in room_agents:
            agent = self.agents.agent(name)
            if agent is not None and agent.display_name and agent.display_name != agent.agent_name:
                names[agent.display_name] = agent.agent_name
        for display in sorted(names, key=len, reverse=True):
            content = re.sub(r"(?<![\w@.])@" + re.escape(display) + r"(?![\w-])", "@" + names[display],
                             content, flags=re.IGNORECASE)
        return content

    def _check_mentions(self, room_agents: tuple[str, ...], content: str) -> None:
        """A guest may address only the agents in this room."""
        names = set(_MENTION.findall(content))
        if not names:
            return
        if any(self.agents.agent(name) is not None for name in sorted(names - set(room_agents))):
            raise OtherAgentNamed()

    def _receipt(self, delivery: _Key) -> Message | None:
        saved = self.messages.get(delivery.message_id)
        if saved is not None:
            try:
                check_delivery_fingerprint(saved.metadata, delivery.fingerprint)
            except ValueError as exc:
                raise KeyConflict(str(exc)) from exc
        return saved

    def _later_receipt(self, delivery: _Key | None) -> Message | None:
        # A concurrent retry may have finished while this post waited on the budgets.
        return self._receipt(delivery) if delivery is not None else None

    def _claim(self, source: str, delivery: _Key | None) -> None:
        if delivery is None:
            return
        self.messages.claim_key(source, delivery.key)
        if (saved := self._receipt(delivery)) is not None:
            raise _Receipt(saved)

    async def _stage(self, message: RoomPostMessage, parent: Callable[[], None], workspace_token: bool,
                     require_login: bool) -> AppendedMessage:
        # Rule 8: today's event guard, which can refuse here only a Workspace with no token that
        # requires login (an old row).
        if not workspace_token and require_login:
            raise NotDelivered()
        try:
            return await self.staging.stage_message(message, stage_parent=parent)
        except PrivateRoomPostRefused as exc:
            raise NotDelivered() from exc


def _message(workspace: str, source: str, room: str, payload: dict, metadata: dict) -> RoomPostMessage:
    return RoomPostMessage(str(uuid.uuid4()), workspace, "workspace.message.posted", source,
                           RoomAddress(f"channel/{room}"), int(time.time() * 1000), payload, metadata, "channel")


def _delivery_key(message: RoomPostMessage, raw: str | None) -> _Key | None:
    key = (raw or "").strip()
    if not key:
        return None
    if len(key) > MAX_KEY_CHARS:
        raise KeyTooLong()
    # The guest page reconciles the receipt and any earlier poll using this key.
    message.metadata["client_key"] = key
    return _Key(key, delivery_id(message.network_id, message.source, key), delivery_fingerprint(message))


def _keyed(message: RoomPostMessage, delivery: _Key) -> RoomPostMessage:
    message.metadata["_delivery_hash"] = delivery.fingerprint
    return RoomPostMessage(delivery.message_id, message.network_id, message.type, message.source, message.target,
                           message.timestamp, message.payload, message.metadata, message.visibility)


def _addressed(room_agents: tuple[str, ...], content: str) -> list[str]:
    """The room's agents a message addresses (@handle anywhere)."""
    names = set(_MENTION.findall(content or ""))
    return [name for name in room_agents if name in names]
