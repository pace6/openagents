"""Reading conversations and keeping a participant's place in them."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol, TypeVar

from app.business.shared_facts import Messages as SharedMessages

if TYPE_CHECKING:
    from app.business.assistant_answers import FinishedAssistantAnswer, SilentAnswerReceipt
    from app.business.assistant_notes import AssistantNote, AssistantNoteDraft


Result = TypeVar("Result")
LINK_PREVIEW_PENDING = "link_preview_pending"
LINK_PREVIEW = "link_preview"


@dataclass(frozen=True)
class Message:
    id: str
    network_id: str
    type: str
    source: str
    target: str
    timestamp: int
    payload: dict | None
    metadata: dict | None
    visibility: str | None


@dataclass(frozen=True)
class AppendedMessage:
    message: Message
    notices: tuple[Message, ...]


@dataclass(frozen=True)
class ApprovedTarget:
    agent: str


@dataclass(frozen=True)
class Poll:
    channel: str | None
    target: str | None
    conversation: str | None
    member: str | None
    after: str | None
    before: str | None
    sort: str | None
    limit: int
    event_type: str | None
    search: str | None
    exclude_message_types: str | None
    hidden_targets: set[str]
    dm_addresses: list[str] | None


def dm_privacy_addresses(viewer) -> list[str] | None:
    """Addresses that count as "me" for DM privacy, or None for no filter.

    A person: their `human:<email>` (an anonymous visitor: none, so they see
    only unattributed DMs). An identified agent: its own `openagents:<name>`
    plus its human owner's address — agents inherit what their owner can see.
    Machine callers without an identity keep full read (legacy).
    """
    kind = getattr(viewer, "kind", None)
    if kind == "human":
        return [f"human:{viewer.email}"] if viewer.email else []
    if kind == "agent" and getattr(viewer, "agent_name", None):
        out = [f"openagents:{viewer.agent_name}"]
        if getattr(viewer, "owner_email", None):
            out.append(f"human:{viewer.owner_email}")
        return out
    return None


@dataclass(frozen=True)
class LatestHistory:
    limit: int
    offset: int


@dataclass(frozen=True)
class HistoryAnchor:
    timestamp: int
    id: str


@dataclass(frozen=True)
class SnapshotHistory:
    before: int
    limit: int
    offset: int
    exclude_message: str | None
    after: HistoryAnchor | None = None


@dataclass(frozen=True)
class GuestHistory:
    limit: int
    after: str | None
    before: str | None


@dataclass(frozen=True)
class AssistantHistory:
    room: str
    before: int
    after: int


@dataclass(frozen=True)
class AssistantTimeline:
    after: str | None
    before: str | None
    sort: str
    limit: int


@dataclass(frozen=True)
class AssistantTextPage:
    offset: int


@dataclass(frozen=True)
class HistorySelection:
    exclude_routing: bool = False
    unrecalled: bool = False
    participant_senders: bool = False
    channel_history: bool = False


@dataclass(frozen=True)
class RoomHistory:
    room: str
    window: LatestHistory | SnapshotHistory | GuestHistory


@dataclass(frozen=True)
class DirectHistory:
    sender: str
    recipient: str
    window: SnapshotHistory


@dataclass(frozen=True)
class ThreadHistory:
    request: RoomHistory | DirectHistory | None
    after: HistoryAnchor | None
    missing_until_id: bool

    def batch(self, offset: int, limit: int) -> RoomHistory | DirectHistory | None:
        if self.request is None:
            return None
        return replace(self.request, window=replace(self.request.window, offset=offset, limit=limit, after=self.after))


@dataclass(frozen=True)
class BotThread:
    addressed: Message | None
    history: ThreadHistory


@dataclass(frozen=True)
class Page:
    rows: list[Message]
    after_position: dict | None = None
    head_snapshot: dict | None = None
    empty_membership: bool = False
    invalid_conversation: bool = False
    scanned_cursor: str | None = None
    scanned_more: bool | None = None
    private_note: Message | None = None
    has_more: bool = False
    oldest_id: str | None = None
    newest_id: str | None = None
    next_cursor: str | None = None


class RoomHidden(ValueError):
    def __init__(self):
        super().__init__("No access to this thread")


def require_visible_poll_room(request: Poll) -> None:
    if ((request.channel and f"channel/{request.channel}" in request.hidden_targets)
            or (request.target and request.target in request.hidden_targets)):
        raise RoomHidden()


def resume_cursor(head, newest, incoming):
    # Never move backward from a returned event or a valid incoming cursor.
    # At equal timestamps, prefer the DB-ordered position over Python collation.
    position = newest or incoming
    if head and (not position or head["timestamp"] > position["timestamp"]):
        position = head
    return position["id"] if position else None


def finish_poll_page(page, request: Poll, *, inbox: bool = False):
    """Apply the wire page limit and compute its cursors from the read facts."""
    if page.empty_membership or page.invalid_conversation:
        return page
    has_more = page.scanned_more if page.scanned_more is not None else len(page.rows) > request.limit
    rows = page.rows[:request.limit]
    oldest = (rows[-1] if request.sort == "desc" else rows[0]) if rows else None
    newest = (rows[0] if request.sort == "desc" else rows[-1]) if rows else None
    next_cursor = None
    if inbox:
        if has_more:
            next_cursor = page.scanned_cursor or (newest.id if newest else None)
        else:
            position = {"id": newest.id, "timestamp": newest.timestamp} if newest else None
            next_cursor = resume_cursor(page.head_snapshot, position, page.after_position)
    return replace(page, rows=rows, has_more=has_more, oldest_id=oldest.id if oldest else None,
                   newest_id=newest.id if newest else None, next_cursor=next_cursor)


class UnknownHistoryCursor(ValueError):
    pass


@dataclass(frozen=True)
class AsyncEffect:
    run: Callable[[], Awaitable[None]]


class UnitOfWork(Protocol):
    def open(self) -> None: ...
    def write(self) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def after_commit(self, effect: Callable[[], None] | AsyncEffect) -> None: ...


class Delivery(Protocol):
    async def deliver(self, item: Message) -> None: ...


class Messages(SharedMessages, Protocol):
    def citing(self, message_id: str) -> tuple[Message, ...]: ...

    def rewrite(self, messages: tuple[Message, ...]) -> None: ...

    def append(self, message: Message) -> AppendedMessage: ...

    def append_history(self, message: Message) -> None: ...

    def page(self, request: Poll | RoomHistory | DirectHistory,
             selection: HistorySelection = HistorySelection()) -> Page: ...

    def signed_trigger(self, message_id: str) -> Message | None:
        """Find the physical receipt of a verified wake in its Workspace."""
        ...

    def history_anchor(self, request: RoomHistory | DirectHistory, message_id: str,
                       selection: HistorySelection) -> HistoryAnchor | None: ...

    def save_read_marker(self, person: str, markers: dict[str, int | None]) -> tuple[dict, dict]: ...

    def read_markers(self, person: str) -> Mapping[str, int]:
        """The person's stored read markers, by conversation."""
        ...

    def latest_per_room(self, type_prefix: str | None, hidden_rooms: frozenset[str] | None,
                        dm_addresses: tuple[str, ...] | None) -> Mapping[str, Message]:
        """By room name: each room's newest message whose type starts with the prefix
        (any type when empty), after leaving out the hidden rooms and the direct rows
        the addresses may not see. None filters mean none applied."""
        ...

    def room_activity(self, markers: Mapping[str, int], viewer_email: str, cutoff: int,
                      cap: int) -> Mapping[str, "RoomUnread"]:
        """By marked room: the incoming chat after its marker and inside the window,
        up to the cap, and the newest agent reply among them requested by the viewer."""
        ...


@dataclass(frozen=True)
class RoomUnread:
    read_at: int
    unread_count: int
    completion_at: int | None


def merge_read_markers(sent: Mapping[str, int], stored: Mapping[str, int]) -> dict[str, int]:
    """A read marker is the newer of the stored one and the one the client sent."""
    merged = dict(sent)
    for key, at in stored.items():
        if key not in merged or at > merged[key]:
            merged[key] = at
    return merged


class Inbox(Protocol):
    def after(self, agent: str, request: Poll) -> Page:
        """Read the inbox with a stream-head snapshot from before the page query."""
        ...


class AssistantNotes(Protocol):
    def reachable(self, agent_names: list[str]) -> set[str]: ...

    def live(self, source_id: str, agent: str) -> "AssistantNote | None": ...

    def save(self, note: "AssistantNoteDraft") -> "AssistantNote | None": ...

    def note(self, room: str, agent: str, *, lock: bool = False) -> "AssistantNote | None": ...

    def answered(self, note: "AssistantNote") -> bool: ...

    def receipt(self, room: str, agent: str, receipt_id: str) -> "SilentAnswerReceipt | None": ...

    def touch(self, note: "AssistantNote", *, receipt: "SilentAnswerReceipt | None" = None) -> bool: ...

    def finish(self, note: "AssistantNote", outcome: "FinishedAssistantAnswer") -> None: ...

    def read(self, request: AssistantHistory) -> Page: ...

    def mark_delivered(self, room: str, note: str) -> bool: ...

    def complete_read(self, room: str, agent: str, note: str) -> bool: ...


class ConversationReadPort(Protocol):
    def read_room(self, request: Poll | RoomHistory | AssistantHistory, *,
                  assistant_page: AssistantTimeline | AssistantTextPage = AssistantTextPage(0),
                  present: Callable[[Page], Result] | None = None) -> Page | Result | None: ...

    def read_dm(self, request: Poll | DirectHistory) -> Page: ...

    def plan_thread_history(self, target: str, source: str | None, snapshot: int,
                            addressed: HistoryAnchor | None, until_id: str | None) -> ThreadHistory: ...

    def plan_bot_thread(self, target: str, source: str | None, snapshot: int, message_id: str | None,
                        reaction: str, until_id: str | None) -> BotThread: ...

    def complete_assistant_read(self, room: str, agent: str, note: str) -> bool: ...

    def take_inbox(self, agent: str, request: Poll) -> Page: ...

    def mark_read(self, person: str, markers: dict[str, int | None]) -> tuple[dict, dict]: ...


class ConversationReads:
    def __init__(self, work: UnitOfWork, messages: Messages, inbox: Inbox, notes: AssistantNotes):
        self.work = work
        self.messages = messages
        self.inbox = inbox
        self.notes = notes

    def _run(self, operation, *args):
        self.work.open()
        try:
            result = operation(*args)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return result

    def read_room(self, request: Poll | RoomHistory | AssistantHistory, *,
                  assistant_page: AssistantTimeline | AssistantTextPage = AssistantTextPage(0),
                  present: Callable[[Page], Result] | None = None) -> Page | Result | None:
        if isinstance(request, AssistantHistory):
            return self._run(self._read_assistant_room, request, assistant_page, present)
        if isinstance(request, Poll):
            require_visible_poll_room(request)
            return finish_poll_page(self._run(self.messages.page, request), request)
        return self._run(self.messages.page, request, self._history_selection(request.window))

    def _read_assistant_room(self, request, window, present):
        page = self.notes.read(request)
        note = page.private_note
        if note is None:
            return None
        if isinstance(window, AssistantTimeline):
            start = next((i + 1 for i, row in enumerate(page.rows) if row.id == window.after), 0)
            end = next((i for i, row in enumerate(page.rows) if row.id == window.before), len(page.rows))
            rows = page.rows[start:end]
            if window.sort == "desc":
                rows.reverse()
            page = replace(page, rows=rows[:window.limit], scanned_more=len(rows) > window.limit)
            includes_note = any(row.id == note.id for row in page.rows)
        else:
            # The bot text page always starts with the note before its context.
            includes_note = window.offset == 0
        result = present(page) if present is not None else page
        if includes_note and not self.notes.mark_delivered(request.room, note.id):
            return None
        return result

    @staticmethod
    def _history_selection(window):
        if isinstance(window, GuestHistory):
            return HistorySelection(channel_history=True)
        return HistorySelection(exclude_routing=True, unrecalled=True,
                                participant_senders=isinstance(window, SnapshotHistory))

    def read_dm(self, request: Poll | DirectHistory) -> Page:
        if isinstance(request, Poll):
            require_visible_poll_room(request)
            return finish_poll_page(self._run(self.messages.page, request), request)
        return self._run(self.messages.page, request, self._history_selection(request.window))

    def plan_thread_history(self, target: str, source: str | None, snapshot: int,
                            addressed: HistoryAnchor | None, until_id: str | None) -> ThreadHistory:
        return self._run(self._plan_thread_history, target, source, snapshot, addressed, until_id)

    def plan_bot_thread(self, target: str, source: str | None, snapshot: int, message_id: str | None,
                        reaction: str, until_id: str | None) -> BotThread:
        def plan():
            trigger = self.messages.signed_trigger(message_id) if message_id else None
            addressed = HistoryAnchor(trigger.timestamp, trigger.id) if trigger is not None and not reaction else None
            return BotThread(trigger, self._plan_thread_history(target, source, snapshot, addressed, until_id))

        return self._run(plan)

    def _plan_thread_history(self, target, source, snapshot, addressed, until_id):
        window = SnapshotHistory(snapshot, 0, 0, addressed.id if addressed is not None else None)
        request = None
        if target.startswith("channel/"):
            request = RoomHistory(target.removeprefix("channel/"), window)
        elif source and target != source:
            request = DirectHistory(source, target, window)

        after = None
        if until_id is not None:
            if addressed is not None and addressed.id == until_id:
                after = addressed
            elif request is not None and "\x00" not in until_id:
                anchor = self.messages.history_anchor(request, until_id, self._history_selection(window))
                if anchor is not None and anchor.timestamp < snapshot:
                    after = anchor
        return ThreadHistory(request, after, missing_until_id=until_id is not None and after is None)

    def complete_assistant_read(self, room: str, agent: str, note: str) -> bool:
        return self._run(self.notes.complete_read, room, agent, note)

    def take_inbox(self, agent: str, request: Poll) -> Page:
        require_visible_poll_room(request)
        return finish_poll_page(self._run(self.inbox.after, agent, request), request, inbox=True)

    def mark_read(self, person: str, markers: dict[str, int | None]) -> tuple[dict, dict]:
        return self._run(self.messages.save_read_marker, person, markers)
