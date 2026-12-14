"""Decide who is told about a posted message, then write the notices and send the room push.

A posted message can tell people in three ways:

* an inbox notice to one person (a direct message, or a mention in a room),
  whose push goes to that person's devices;
* an "issue_completed" notice to the person who asked an issue's agent for the work;
* a room push to the people who joined the room.

Who is told is decided here. Reading the facts, writing the notices and
sending to devices are the driven ports' work.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Protocol

from app.business.access import Principal
from app.business.conversations import Message, UnitOfWork
from app.business.direct_messages import (
    COMPLETED_STATUS_KINDS, FAILED_STATUS_KINDS, dm_session_id, structured_status_kind,
)
from app.business.message_identity import human_sender_email
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.room_routing import has_all_mention
from app.business.shared_facts import Access, Rooms

MESSAGE_POSTED = "workspace.message.posted"
SNIPPET_MAX = 240
DM_BURST_WINDOW = timedelta(minutes=10)

_EMAIL_MENTION = re.compile(r"@([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_HANDLE_MENTION = re.compile(r"@([\w][\w\-_]{0,63})")

# Session-control phrases that end an agent's turn (the Swift client's isTerminalStatus).
_TERMINAL_STATUS_PATTERNS = ("stopped", "stopping failed", "session restarted", "restart failed")
# Intermediate process output: tool calls, legacy step markers, runtime placeholders.
_INTERMEDIATE_STEP = re.compile(
    r"^(?:[A-Za-z_][\w\-]*\s*›|\*\*(?:Using tool|Running|Editing|Thinking):\*\*"
    r"|thinking\.{3}?$|Compacting conversation|processing queued message"
    r"|message queued)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# What the decision returns
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DmRefresh:
    """Another direct message while the sender's earlier notice is unread: refresh it, push nothing."""
    notice_id: str
    title: str
    message: str
    channel_name: str


@dataclass(frozen=True)
class PushSender:
    """Who a push names: kind "bot" with the agent name, or "person" with the email."""
    kind: str
    id: str


@dataclass(frozen=True)
class RoomPush:
    message: Message
    reason: str
    recipients: frozenset[str]
    sender_email: str | None
    sender: PushSender | None


Notice = NotificationDraft | DmRefresh


@dataclass(frozen=True)
class Audience:
    notices: tuple[Notice, ...] = ()
    room_push: RoomPush | None = None


# ---------------------------------------------------------------------------
# Driven ports
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UnreadDm:
    id: str
    created_at: datetime


@dataclass(frozen=True)
class LinkedIssue:
    id: str
    title: str
    number: int | None


@dataclass(frozen=True)
class IssueRoom:
    name: str
    issues: tuple[LinkedIssue, ...]


class PostAudienceFacts(Protocol):
    # [DRIVEN-PORT]: PostAudienceFacts.person_keys()
    def person_keys(self) -> Mapping[str, str]:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: returns what a person can be @-named by (email local part, display-name slug, first name),
        each with its email. It reads in the operation's unit of work and takes no lock.
        """

    # [DRIVEN-PORT]: PostAudienceFacts.display_name(email)
    def display_name(self, email: str) -> str | None:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: returns a person's display name, or None. No lock.
        """

    # [DRIVEN-PORT]: PostAudienceFacts.member(email)
    def member(self, email: str) -> Principal | None:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: returns the person's principal with their current Workspace role, or None for a person
        without a Workspace role. No lock.
        Not guaranteed: whether that person can read a particular room.
        """

    # [DRIVEN-PORT]: PostAudienceFacts.joined_people(room)
    def joined_people(self, room: str) -> tuple[str, ...]:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: returns the email addresses of the named room's person members. No lock.
        """

    # [DRIVEN-PORT]: PostAudienceFacts.unread_dm(recipient, sender)
    def unread_dm(self, recipient: str, sender: str) -> UnreadDm | None:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: returns the latest unread, active "dm" notice from this sender address to the recipient,
        or None. No lock.
        """

    # [DRIVEN-PORT]: PostAudienceFacts.persisted_post(message_id)
    def persisted_post(self, message_id: str) -> Message | None:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: returns the saved message, locked until commit so a second delivery of it waits; None
        when it is not saved.
        """

    # [DRIVEN-PORT]: PostAudienceFacts.issue_room(room)
    def issue_room(self, room: str) -> IssueRoom | None:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: returns the room, unless deleted, with the issues it works on; None otherwise. No lock.
        """

    # [DRIVEN-PORT]: PostAudienceFacts.workspace_ref()
    def workspace_ref(self) -> str:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: returns the workspace's slug, or its id when it has none: the first part of an issue
        link.
        """

    # [DRIVEN-PORT]: PostAudienceFacts.completion_sent(ref, requester)
    def completion_sent(self, ref: str, requester: str) -> bool:
        """Concept: the people, rooms and notices a post's audience is worked out from.
        Contract: reports whether a completion notice with that reference already went to the requester.
        No lock.
        """


class DmNotices(Protocol):
    # [DRIVEN-PORT]: DmNotices.refresh_dm(refresh, when)
    def refresh_dm(self, refresh: DmRefresh, when: datetime) -> None:
        """Concept: a person's unread DM notice.
        Contract: replaces the loaded notice's text, title, time and room with the newer message's and
        flushes it in the unit of work.
        """


class RoomPushDelivery(Protocol):
    # [DRIVEN-PORT]: RoomPushDelivery.push(workspace, push)
    def push(self, workspace: str, push: RoomPush) -> None:
        """Concept: a push to the devices of a room post's recipients.
        Contract: sends to the recipients' devices, after their own device preferences. A failed send is
        logged and not raised.
        Not guaranteed: that a device receives it.
        """


class PostAudiencePort(Protocol):
    # [DRIVING-PORT]: PostAudiencePort.tell(message, *, person_notices)
    def tell(self, message: Message, *, person_notices: bool = True) -> None:
        """Use case: R3.1.
        Concept: telling the people a posted message concerns.
        Contract: in one unit of work, works out the message's audience, stages a notice for each person it
        concerns, or refreshes their unread DM notice, and commits; a room push to the recipients' devices
        follows the commit. The audience decision takes `person_notices`. It runs as the
        effect of a committed post: message adapters, routing choice delivery and link previews also call
        it.
        Not guaranteed: that a person is notified or a device receives the push.
        """


# ---------------------------------------------------------------------------
# Rules on text and addresses
# ---------------------------------------------------------------------------

def snippet(content) -> str:
    text = str(content or "").strip()
    if len(text) > SNIPPET_MAX:
        text = text[: SNIPPET_MAX - 1] + "…"
    return text or "(no content)"


def readable_mentions(content, display_name: Callable[[str], str | None]) -> str:
    """`@sam@acme.test` → `@Sam Okafor`, the way the web app renders it."""

    def name(match):
        email = match.group(1).lower()
        return "@" + (display_name(email) or email)

    return _EMAIL_MENTION.sub(name, str(content or ""))


def handles(content: str) -> set[str]:
    return {m.group(1).lower() for m in _HANDLE_MENTION.finditer(content or "")}


def _norm(email) -> str | None:
    value = email.strip().lower() if isinstance(email, str) else ""
    return value or None


def mentioned_emails(payload: dict, person_keys: Callable[[], Mapping[str, str]]) -> set[str]:
    """People a message names: the composer's list, `@email` and `@key` (not yet filtered by access)."""
    out: set[str] = set()
    raw = payload.get("mentioned_humans")
    if isinstance(raw, (list, tuple)):
        for item in raw:
            email = _norm(item)
            if email and "@" in email:
                out.add(email)
    content = str(payload.get("content") or "")
    if content:
        out.update(m.group(1).lower() for m in _EMAIL_MENTION.finditer(content))
        if "@" in content:
            keys = person_keys()
            out.update(keys[key] for key in handles(content) if key not in ("all", "bots") and key in keys)
    return out


def is_intermediate_step(content: str) -> bool:
    return bool(_INTERMEDIATE_STEP.match(content.lstrip()))


def _person_email(address: str) -> str | None:
    """`human:<email>` → email; anything else (agents, `human:user`) → None."""
    if not isinstance(address, str) or not address.startswith("human:"):
        return None
    rest = _norm(address[len("human:"):])
    return rest if rest and "@" in rest else None


def _notice_sender_email(message: Message) -> str | None:
    """The person a notice is from: the address's email, else the email the client sent."""
    email = _person_email(message.source)
    if email:
        return email
    if message.source.startswith("human:"):
        return human_sender_email(message.payload, message.metadata)
    return None


def _push_sender_email(message: Message) -> str | None:
    """The signed-in sender of a person's post, whose own devices a room push skips."""
    if not message.source.startswith("human:"):
        return None
    return human_sender_email(message.payload, message.metadata)


def push_sender(source: str, sender_email: str | None) -> PushSender | None:
    """A push names its sender: an agent by name, a person by email; the system names no one."""
    kind, _, ident = str(source or "").partition(":")
    if kind == "openagents" and ident:
        return PushSender("bot", ident)
    email = str(sender_email or (ident if kind == "human" else "")).strip().lower()
    return PushSender("person", email) if "@" in email else None


def _sender_name(message: Message, sender_email: str | None, facts: PostAudienceFacts) -> str:
    name = (message.payload or {}).get("sender_name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    if sender_email:
        return facts.display_name(sender_email) or sender_email
    source = message.source or ""
    return source.split(":", 1)[1] if ":" in source else (source or "Someone")


def _is_chat(message: Message) -> bool:
    return (message.payload or {}).get("message_type") in (None, "", "chat")


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------

def notices_replace_the_room_push(message: Message) -> bool:
    """An agent's chat that told someone is not pushed to the room as well.

    A person's post keeps its room push for everyone it did not tell (`_room_push`).
    """
    return message.source.startswith("openagents:") and _is_chat(message)


def decide(message: Message, facts: PostAudienceFacts, rooms: Rooms, access: Access,
           now: datetime, *, person_notices: bool = True) -> Audience:
    """Who is told about `message`, and how.

    `person_notices` False: the entry runs for a person's post whose own post
    effects did not run (a copy or a request staged by another operation);
    that post tells only the room, never named people.
    """
    if message.type != MESSAGE_POSTED:
        return Audience()
    agent = message.source.startswith("openagents:")
    notices: tuple[Notice, ...] = ()
    told: frozenset[str] = frozenset()
    if (agent and notices_replace_the_room_push(message)) or (not agent and person_notices):
        notices, told = _tell_people(message, facts, rooms, access, now)
    addressed = told if notices_replace_the_room_push(message) else frozenset()

    handled, completions = _issue_completion(message, facts, rooms, access, addressed)
    if handled:
        return Audience(notices + completions)
    if addressed:
        return Audience(notices)
    return Audience(notices, _room_push(message, facts, told, own_post=not agent and person_notices))


def _tell_people(message: Message, facts: PostAudienceFacts, rooms: Rooms, access: Access, now: datetime) -> tuple[tuple[Notice, ...], frozenset[str]]:
    if not _is_chat(message):
        return (), frozenset()
    target = message.target or ""
    if message.visibility == "direct" and target.startswith("human:"):
        return _tell_dm_recipient(message, facts, now)
    if target.startswith("channel/"):
        return _tell_named_people(message, facts, rooms, access)
    return (), frozenset()


def _tell_dm_recipient(message: Message, facts: PostAudienceFacts, now: datetime):
    source, target = message.source, message.target
    recipient = _person_email(target)
    if not recipient:
        return (), frozenset()
    sender_email = _notice_sender_email(message)
    if sender_email == recipient or source == target or facts.member(recipient) is None:
        return (), frozenset()
    title = f"{_sender_name(message, sender_email, facts)} ส่งข้อความถึงคุณ"
    text = snippet(readable_mentions((message.payload or {}).get("content"), facts.display_name))
    session = dm_session_id(source, target)
    latest = facts.unread_dm(recipient, source)
    if latest is not None and now - latest.created_at <= DM_BURST_WINDOW:
        return (DmRefresh(latest.id, title, text, session),), frozenset({recipient})
    draft = NotificationDraft(source=source, title=title, message=text, channel_name=session, reason="mention",
                              push=True, recipient_email=recipient, kind="dm")
    return (draft,), frozenset({recipient})


def _tell_named_people(message: Message, facts: PostAudienceFacts, rooms: Rooms, access: Access):
    payload = message.payload or {}
    content = str(payload.get("content") or "")
    recipients = mentioned_emails(payload, facts.person_keys)
    sender_email = _notice_sender_email(message)
    room_name = message.target[len("channel/"):]
    room = rooms.room(room_name)
    if room is not None and has_all_mention(content):
        recipients.update(_norm(email) for email in facts.joined_people(room_name))
        recipients.discard(None)
    if sender_email:
        recipients.discard(sender_email)
    if not recipients:
        return (), frozenset()
    room_title = (room.title if room is not None and room.title else None) or room_name
    title = f"{_sender_name(message, sender_email, facts)} พูดถึงคุณใน {room_title}"
    text = snippet(readable_mentions(payload.get("content"), facts.display_name))
    drafts = tuple(
        NotificationDraft(source=message.source, title=title, message=text, channel_name=room_name,
                          reason="mention", push=True, recipient_email=email, kind="mention")
        for email in sorted(recipients)
        if _member_can_read(email, room_name, facts, rooms, access)
    )
    return drafts, frozenset(draft.recipient_email for draft in drafts)


def _member_can_read(email: str, name: str, facts: PostAudienceFacts, rooms: Rooms, access: Access) -> bool:
    viewer = facts.member(email)
    if viewer is None:
        return False
    room = rooms.room(name)
    return room is None or access.can_view_room(viewer, room)


def _issue_completion(message: Message, facts: PostAudienceFacts, rooms: Rooms, access: Access,
                      addressed: frozenset[str]) -> tuple[bool, tuple[Notice, ...]]:
    """An agent's answer in an issue's room tells the person who asked for the work.

    Returns whether the answer completes issue work (then no room push follows,
    even with no one left to tell) and the notices. The saved message decides,
    so a caller's copy cannot name another requester.
    """
    if message.type != MESSAGE_POSTED or not message.source.startswith("openagents:"):
        return False, ()
    record = facts.persisted_post(message.id)
    if record is None or record.type != MESSAGE_POSTED or not record.source.startswith("openagents:"):
        return False, ()
    payload = record.payload or {}
    content = str(payload.get("content") or "").strip()
    kind = structured_status_kind(payload, record.metadata)
    if (payload.get("message_type", "chat") != "chat" or not content or is_intermediate_step(content)
            or (kind and kind not in COMPLETED_STATUS_KINDS)):
        return False, ()
    if not record.target.startswith("channel/"):
        return False, ()
    room = facts.issue_room(record.target[len("channel/"):])
    if room is None or not room.issues:
        return False, ()
    requester = str((record.metadata or {}).get("requester_email") or "").strip().lower()
    if not requester:
        return True, ()
    viewer = facts.member(requester)
    current = rooms.room(room.name)
    if viewer is None or current is None or current.status in (None, "deleted") or not access.can_view_room(viewer, current):
        return True, ()
    name = record.source.split(":", 1)[1]
    notices = []
    for issue in room.issues:
        ref = f"{record.id}:{issue.id}"
        if facts.completion_sent(ref, requester):
            continue
        notices.append(NotificationDraft(
            source=record.source, title=f"{name} finished work on your issue",
            message=f"{issue.title}\n{content[:240]}", channel_name=room.name,
            link_url=f"/{facts.workspace_ref()}/issues/{issue.number or issue.id}",
            recipient_email=requester, kind="issue_completed", action_ref=ref,
            # The person's mention notice already pushed; one push, not two.
            push=requester not in addressed,
        ))
    return True, tuple(notices)


def room_push_reason(message: Message) -> tuple[bool, str]:
    """Whether the room is pushed, and its reason.

    An @-handle never changes the reason: naming a bot or a person pushes the message as it would be without it.
    """
    payload = message.payload or {}
    message_type = str(payload.get("message_type") or "chat")
    content = str(payload.get("content")) if payload.get("content") else ""
    if message_type == "thinking" or is_intermediate_step(content):
        return False, ""

    status = structured_status_kind(message.payload, message.metadata)
    if status in COMPLETED_STATUS_KINDS:
        return True, "task_completed"
    if status in FAILED_STATUS_KINDS or message_type == "error":
        return True, "error"
    if message_type == "chat":
        # An agent's visible reply counts as a completion for default phone preferences.
        return True, ("task_completed" if message.source.startswith("openagents:") else "chat")
    if message_type == "status" and any(p in content.lower() for p in _TERMINAL_STATUS_PATTERNS):
        return True, "status"
    return False, ""


def _names_a_person(message: Message, facts: PostAudienceFacts) -> bool:
    """Whether the message's text names a person by @-handle."""
    mentions = handles(str((message.payload or {}).get("content") or ""))
    if not mentions:
        return False
    keys = facts.person_keys()
    return any(mention in keys for mention in mentions)


def _room_push(message: Message, facts: PostAudienceFacts, told: frozenset[str], *,
               own_post: bool) -> RoomPush | None:
    """The room push: everyone joined, except the sender and the people `told` by their own notice.

    `own_post` is a person's post told from its own post effects. Any other post (an agent's, or a person's
    message whose own post effects did not run) that names a person by @-handle is not pushed to the room.
    """
    should, reason = room_push_reason(message)
    if not should or (not own_post and _names_a_person(message, facts)):
        return None
    target = message.target or ""
    room = target[len("channel/"):] if target.startswith("channel/") else ""
    sender_email = _push_sender_email(message)
    joined = frozenset(email for email in (facts.joined_people(room) if room else ()) if email)
    recipients = joined - {sender_email} - told
    if not recipients:
        return None
    return RoomPush(message, reason, recipients, sender_email, push_sender(message.source, sender_email))


# ---------------------------------------------------------------------------
# The operation
# ---------------------------------------------------------------------------

class PostAudience:
    def __init__(self, work: UnitOfWork, facts: PostAudienceFacts, staging: NotificationStaging,
                 dm_notices: DmNotices, devices: RoomPushDelivery, clock: Callable[[], datetime],
                 rooms: Rooms, access: Access):
        self.work = work
        self.facts = facts
        self.staging = staging
        self.dm_notices = dm_notices
        self.devices = devices
        self.clock = clock
        self.rooms = rooms
        self.access = access

    def tell(self, message: Message, *, person_notices: bool = True) -> None:
        now = self.clock()
        self.work.open()
        try:
            audience = decide(message, self.facts, self.rooms, self.access, now, person_notices=person_notices)
            for notice in audience.notices:
                if isinstance(notice, DmRefresh):
                    self.dm_notices.refresh_dm(notice, now)
                else:
                    self.staging.notify(message.network_id, notice, after_commit=self.work.after_commit)
            if audience.notices:
                self.work.write()
            if audience.room_push is not None:
                self.work.after_commit(partial(self.devices.push, message.network_id, audience.room_push))
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
