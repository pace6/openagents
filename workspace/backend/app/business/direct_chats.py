"""A person's list of their direct chats, and their pin and star on each."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from app.business.conversations import ConversationMessages, UnitOfWork, merge_read_markers


@dataclass(frozen=True)
class DmViewer:
    """Who asks. `addresses` are the viewer's own DM addresses (a person's
    `human:<email>`; an agent's `openagents:<name>` and its owner's address);
    None for a machine without an identity, which sees every pair. `person` is
    the signed-in person's email, None for agents, machines and visitors."""
    addresses: tuple[str, ...] | None
    person: str | None


@dataclass(frozen=True)
class PairTotal:
    agent_a: str
    agent_b: str
    last_ts: int
    msg_count: int


@dataclass(frozen=True)
class PairPreview:
    content: object
    sender: str
    timestamp: int


@dataclass(frozen=True)
class PairDetail:
    preview: PairPreview
    unread: int


@dataclass(frozen=True)
class DmPreference:
    pinned: bool
    starred: bool


@dataclass(frozen=True)
class DmPreferenceChange:
    """A change to a person's pin and star; None leaves that value as stored."""
    pinned: bool | None
    starred: bool | None


@dataclass(frozen=True)
class ConversationSummary:
    agents: tuple[str, str]
    pinned: bool
    starred: bool
    preview: PairPreview
    message_count: int
    unread_count: int | None
    read_at: int | None


@dataclass(frozen=True)
class ConversationList:
    conversations: tuple[ConversationSummary, ...]


class ConversationsWarming(RuntimeError):
    """The Workspace's DM totals are being built; the caller may retry."""


class SignInRequired(PermissionError):
    def __init__(self):
        super().__init__("Sign in to save personal preferences")


class NotAParty(LookupError):
    def __init__(self):
        super().__init__("Thread not found")


def is_person_address(address: str) -> bool:
    """A DM side that is a person identified by email (`human:<email>`)."""
    return address.startswith("human:") and "@" in address


def dm_pair_visible(a: str, b: str, addresses) -> bool:
    """A direct pair is shown when no side is a person with an email, or when
    the viewer is one of its sides. A viewer with no addresses (None, a
    machine) sees every pair."""
    if addresses is None:
        return True
    if a in addresses or b in addresses:
        return True
    return not (is_person_address(a) or is_person_address(b))


def direct_pair(session_key: str) -> tuple[str, str] | None:
    """The two sides of a `dm:<a>,<b>` key, or None when the key names no direct pair."""
    if not session_key.startswith("dm:"):
        return None
    pair = session_key[3:].split(",")
    if any(side.lower() == "human:system" for side in pair):
        return None
    if len(pair) != 2 or any(not (side.startswith("human:") or side.startswith("openagents:"))
                             or not side.split(":", 1)[1] for side in pair):
        return None
    return pair[0], pair[1]


def session_key(a: str, b: str) -> str:
    return f"dm:{a},{b}"


class ConversationTotals(Protocol):
    def pairs(self) -> tuple[PairTotal, ...]:
        """Every direct pair of the Workspace with its message count and last
        time, without control messages or system sides. May raise ConversationsWarming."""
        ...

    def details(self, pairs: tuple[PairTotal, ...], addresses: list[str],
                markers: Mapping[str, int]) -> Mapping[str, PairDetail]:
        """By session key: each pair's newest message and the incoming chat after its marker."""
        ...


class DirectPreferences(Protocol):
    def for_person(self, person: str) -> Mapping[str, DmPreference]: ...

    def save(self, person: str, pair: str, change: DmPreferenceChange) -> DmPreference: ...


class DirectChatPort(Protocol):
    def list_conversations(self, viewer: DmViewer, sent_markers: Mapping[str, int], *,
                           agent: str | None = None, limit: int = 20) -> ConversationList: ...

    def set_dm_preference(self, viewer: DmViewer, pair: str | None, pinned: bool | None,
                          starred: bool | None) -> DmPreference: ...


class DirectChats:
    def __init__(self, work: UnitOfWork, totals: ConversationTotals, messages: ConversationMessages,
                 preferences: DirectPreferences):
        self.work = work
        self.totals = totals
        self.messages = messages
        self.preferences = preferences

    def list_conversations(self, viewer: DmViewer, sent_markers: Mapping[str, int], *,
                           agent: str | None = None, limit: int = 20) -> ConversationList:
        self.work.open()
        try:
            result = self._list(viewer, sent_markers, agent, limit)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return result

    def _list(self, viewer, sent_markers, agent, limit):
        pairs = [p for p in self.totals.pairs()
                 if (not agent or agent in (p.agent_a, p.agent_b))
                 and dm_pair_visible(p.agent_a, p.agent_b, viewer.addresses)]
        pairs.sort(key=lambda p: (-p.last_ts, p.agent_a, p.agent_b))
        pairs = tuple(pairs[:limit])
        markers = dict(sent_markers)
        if viewer.person:
            stored = {k: v for k, v in self.messages.read_markers(viewer.person).items() if k.startswith("dm:")}
            markers = merge_read_markers(markers, stored)
        preferences = self.preferences.for_person(viewer.person) if viewer.person else {}
        details = self.totals.details(pairs, [*(viewer.addresses or ()), "human:user"], markers)
        conversations = []
        for pair in pairs:
            key = session_key(pair.agent_a, pair.agent_b)
            detail = details.get(key)
            if detail is None:
                continue
            read_at = markers.get(key)
            preference = preferences.get(key)
            conversations.append(ConversationSummary(
                agents=(pair.agent_a, pair.agent_b),
                pinned=bool(preference and preference.pinned),
                starred=bool(preference and preference.starred),
                preview=detail.preview,
                message_count=pair.msg_count,
                unread_count=detail.unread if read_at is not None else None,
                read_at=read_at,
            ))
        return ConversationList(tuple(conversations))

    def set_dm_preference(self, viewer: DmViewer, pair: str | None, pinned: bool | None,
                          starred: bool | None) -> DmPreference:
        if not viewer.person:
            raise SignInRequired()
        sides = direct_pair(pair) if pair is not None else None
        if sides is None or not dm_pair_visible(*sides, viewer.addresses):
            raise NotAParty()
        self.work.open()
        try:
            saved = self.preferences.save(viewer.person, pair, DmPreferenceChange(pinned, starred))
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return saved
