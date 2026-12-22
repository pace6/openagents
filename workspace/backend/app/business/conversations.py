"""Reading conversations and keeping a participant's place in them."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol, TypeVar

from app.business.shared_facts import Messages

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
    start: HistoryAnchor | None = None

    def batch(self, offset: int, limit: int) -> RoomHistory | DirectHistory | None:
        if self.request is None:
            return None
        return replace(self.request, window=replace(self.request.window, offset=offset, limit=limit,
                                                    after=self.after or self.start))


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
    # [DRIVEN-PORT]: UnitOfWork.open()
    def open(self) -> None:
        """Concept: one operation's database writes and the effects they cause.
        Contract: starts the operation's unit of work on the scope's session, with no write marked and no
        effect registered. For a reply a hosted runtime sends, it takes a savepoint, so `rollback` undoes
        only the reply's own writes; what the runtime staged earlier in the same session (a generated file)
        stays and commits with it.
        """

    # [DRIVEN-PORT]: UnitOfWork.write()
    def write(self) -> None:
        """Concept: one operation's database writes and the effects they cause.
        Contract: marks that the operation has staged a write, so `commit` commits the session.
        """

    # [DRIVEN-PORT]: UnitOfWork.commit()
    def commit(self) -> None:
        """Concept: one operation's database writes and the effects they cause.
        Contract: commits the session when a write was marked, then schedules the registered effects. With
        no write marked it commits nothing: a read shares the caller's session, and only read locks a port
        asked to release are released. A failed commit drops the registered effects and is raised.
        Not guaranteed: that an effect succeeds; an effect lost because the process stops after the commit
        and before the effect runs.
        """

    # [DRIVEN-PORT]: UnitOfWork.rollback()
    def rollback(self) -> None:
        """Concept: one operation's database writes and the effects they cause.
        Contract: drops the registered effects and rolls back the session, or only the reply's savepoint
        for a reply a hosted runtime sends.
        """

    # [DRIVEN-PORT]: UnitOfWork.after_commit(effect)
    def after_commit(self, effect: Callable[[], None] | AsyncEffect) -> None:
        """Concept: one operation's database writes and the effects they cause.
        Contract: registers an effect to run after the commit and marks a write. When a legacy caller owns
        the session's commit, the effect runs after that caller's commit.
        Not guaranteed: that the effect succeeds or runs when the process stops after the commit.
        """


class Delivery(Protocol):
    # [DRIVEN-PORT]: Delivery.deliver(item)
    async def deliver(self, item: Message) -> None:
        """Concept: telling an agent that an item is for it.
        Contract: runs after the commit. For a bot that Workspace or a provider runs (cloud, hosted,
        Workspace-run), it hands over the saved item and starts the bot's run; a room message starts a run
        only when one of its target agents has an active hosted configuration. An agent that connects
        through the agent network and polls is woken by the committed message itself and finds the item on
        its next inbox read. The Hermes, Pixel Bot and Erawan OPS runtimes record the runs they start and
        pick them up after a restart.
        Not guaranteed: arrival and retry. A bot that Workspace or a provider runs does not poll: a run
        that fails or times out is posted as an error where the item was, but a delivery lost before it
        runs is reported nowhere. A run picked up after a restart may still end in an error.
        """


class ConversationMessages(Messages, Protocol):
    # [DRIVEN-PORT]: ConversationMessages.citing(message_id)
    def citing(self, message_id: str) -> tuple[Message, ...]:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: returns the messages of the Workspace whose reply cites the message. No lock.
        """

    # [DRIVEN-PORT]: ConversationMessages.rewrite(messages)
    def rewrite(self, messages: tuple[Message, ...]) -> None:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: stores the given payload and metadata of existing messages in the unit of work and marks
        a write.
        """

    # [DRIVEN-PORT]: ConversationMessages.append(message)
    def append(self, message: Message) -> AppendedMessage:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: stages and flushes the message in the unit of work, stamped with the later of its own
        time and the current time, and updates its room's last activity. It returns the saved message with
        the notices staged for it, which it orders after the message.
        Not guaranteed: which of two messages written at the same moment through different entry paths
        comes first; (time, id) still gives one fixed order to read them in.
        """

    # [DRIVEN-PORT]: ConversationMessages.append_history(message)
    def append_history(self, message: Message) -> None:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: stages the given event with its own timestamp in the unit of work, without updating the
        room's activity.
        """

    # [DRIVEN-PORT]: ConversationMessages.page(request, selection)
    def page(self, request: Poll | RoomHistory | DirectHistory,
             selection: HistorySelection = HistorySelection()) -> Page:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: returns, in (time, id) order and paged by a cursor on that order, one room's or DM's
        messages that the reader may see, together with the changes to them (a recall, an edit) that a
        reader needs to show them correctly; it leaves out a kind of message only when the caller asks.
        Hiding recalled messages and routing copies from a person's view is the operation's choice, through
        `selection`. A guest history page whose cursor names no message of that room raises
        UnknownHistoryCursor. No lock.
        Not guaranteed: an order between two messages written at the same moment through different entry
        paths, beyond the fixed (time, id) order.
        """

    # [DRIVEN-PORT]: ConversationMessages.signed_trigger(message_id)
    def signed_trigger(self, message_id: str) -> Message | None:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: finds the physical receipt of a verified wake in its Workspace: it returns the receipt by
        its id, within the Workspace, or None.
        """

    # [DRIVEN-PORT]: ConversationMessages.history_anchor(request, message_id, selection)
    def history_anchor(self, request: RoomHistory | DirectHistory, message_id: str,
                       selection: HistorySelection) -> HistoryAnchor | None:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: returns the time and id of the message with the given id when that room's or DM's history
        holds it under the given selection, and None otherwise.
        """

    # [DRIVEN-PORT]: ConversationMessages.save_read_marker(person, markers)
    def save_read_marker(self, person: str, markers: dict[str, int | None]) -> tuple[dict, dict]:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: stages the person's read markers in the unit of work and registers the publication of
        the changes after the commit. A marker only moves forward, never past the server's time, and the
        person's DM and mention signals up to the marker are cleared in the same unit of work. It returns
        the effective markers and the changed ones.
        """

    # [DRIVEN-PORT]: ConversationMessages.read_markers(person)
    def read_markers(self, person: str) -> Mapping[str, int]:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: returns the person's stored read markers, by conversation.
        """

    # [DRIVEN-PORT]: ConversationMessages.latest_per_room(type_prefix, hidden_rooms, dm_addresses)
    def latest_per_room(self, type_prefix: str | None, hidden_rooms: frozenset[str] | None,
                        dm_addresses: tuple[str, ...] | None) -> Mapping[str, Message]:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: returns, by room name, each room's newest message whose type starts with the prefix (any
        type when empty), after leaving out the hidden rooms and the direct rows the addresses may not see.
        None filters mean none applied.
        """

    # [DRIVEN-PORT]: ConversationMessages.room_activity(markers, viewer_email, cutoff, cap)
    def room_activity(self, markers: Mapping[str, int], viewer_email: str, cutoff: int,
                      cap: int) -> Mapping[str, "RoomUnread"]:
        """Concept: a message in a room or a DM, its reactions, and what a participant has read.
        Contract: returns, by marked room, the incoming chat after its marker and inside the window, up to
        the cap, and the newest agent reply among them requested by the viewer.
        """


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
    # [DRIVEN-PORT]: Inbox.after(agent, request)
    def after(self, agent: str, request: Poll) -> Page:
        """Concept: the items waiting for an agent.
        Contract: reads the inbox with a stream-head snapshot from before the page query. It returns, in
        (time, id) order after the request's cursor, among the items the agent may see: the items addressed
        to it, and messages people posted without addressing any agent. With a room scope, only items in
        rooms the agent is a member of. The cursor follows the last scanned row while more items remain;
        when the inbox is drained it can advance to the settled stream head. A live assistant note is
        returned only to the agent it is addressed to, on a read without a scope, and is marked as
        delivered in the unit of work; recording the read in the note store is an effect after the commit.
        If the notes cannot be read, the call fails, so the agent reads again from the same cursor.
        Not guaranteed: an item committed late with a time before the cursor; the stream head settles
        before it is read, which makes this rarer but does not exclude it.
        """


class AssistantNotes(Protocol):
    # [DRIVEN-PORT]: AssistantNotes.reachable(agent_names)
    def reachable(self, agent_names: list[str]) -> set[str]:
        """Concept: a note handing a room message to an assistant.
        Contract: keeps the bot names with an active runtime that can receive notes, or with no runtime and
        a connector agent type.
        """

    # [DRIVEN-PORT]: AssistantNotes.live(source_id, agent)
    def live(self, source_id: str, agent: str) -> "AssistantNote | None":
        """Concept: a note handing a room message to an assistant.
        Contract: returns the unexpired note attempt for the source message and bot, regardless of whether
        the SQL note was committed, or None. It raises a refusal when the note store cannot be read.
        """

    # [DRIVEN-PORT]: AssistantNotes.save(note)
    def save(self, note: "AssistantNoteDraft") -> "AssistantNote | None":
        """Concept: a note handing a room message to an assistant.
        Contract: reserves the note's slot first, then stages the note and the mark on the locked source
        message in the same unit of work. It returns None when it cannot reserve the slot. The note's text
        and context are visible only to the person and the assistant; the room sees only the mark.
        Not guaranteed: a reserved slot released when the operation fails after `save`; it expires on its
        own.
        """

    # [DRIVEN-PORT]: AssistantNotes.note(room, agent, *, lock)
    def note(self, room: str, agent: str, *, lock: bool = False) -> "AssistantNote | None":
        """Concept: a note handing a room message to an assistant.
        Contract: finds the live attempt by private room and addressed bot, or None. With `lock` it locks,
        refreshes and rechecks the source message and the attempt.
        Not guaranteed: a note kept after it expires.
        """

    # [DRIVEN-PORT]: AssistantNotes.answered(note)
    def answered(self, note: "AssistantNote") -> bool:
        """Concept: a note handing a room message to an assistant.
        Contract: checks for an answer on the attempt that `note` last found, or a saved DM to the owner by
        that bot citing the note.
        """

    # [DRIVEN-PORT]: AssistantNotes.receipt(room, agent, receipt_id)
    def receipt(self, room: str, agent: str, receipt_id: str) -> "SilentAnswerReceipt | None":
        """Concept: a note handing a room message to an assistant.
        Contract: returns the silent answer fingerprint for the receipt id, even after expiry, or None.
        """

    # [DRIVEN-PORT]: AssistantNotes.touch(note, *, receipt)
    def touch(self, note: "AssistantNote", *, receipt: "SilentAnswerReceipt | None" = None) -> bool:
        """Concept: a note handing a room message to an assistant.
        Contract: refreshes the existing idle deadline of the attempt that `note` last found, and says
        whether the attempt still exists. A silent reply's receipt marks the attempt answered, and a keyed
        receipt is staged before the touch, in the same unit of work.
        """

    # [DRIVEN-PORT]: AssistantNotes.finish(note, outcome)
    def finish(self, note: "AssistantNote", outcome: "FinishedAssistantAnswer") -> None:
        """Concept: a note handing a room message to an assistant.
        Contract: runs after the DM commits. It records the answer and marks the note answered, or ends a
        failed attempt. If a failed attempt was undelivered, it commits and publishes the missed mark.
        """

    # [DRIVEN-PORT]: AssistantNotes.read(request)
    def read(self, request: AssistantHistory) -> Page:
        """Concept: a note handing a room message to an assistant.
        Contract: returns the note's private room: the source message with its context, the note and the
        assistant's posts there. It returns an empty page with no note when the room cannot be read.
        Not guaranteed: a note readable after it expires.
        """

    # [DRIVEN-PORT]: AssistantNotes.mark_delivered(room, note)
    def mark_delivered(self, room: str, note: str) -> bool:
        """Concept: a note handing a room message to an assistant.
        Contract: marks, on the source message, that the note reached the reading agent, in the unit of
        work, and says whether the note could be confirmed. The read locks it took are released when
        nothing is saved.
        Not guaranteed: the read being recorded in the note store: if that after-commit effect fails or is
        skipped, the note's idle expiry is not refreshed, so the note can expire soon after its agent
        received it.
        """

    # [DRIVEN-PORT]: AssistantNotes.complete_read(room, agent, note)
    def complete_read(self, room: str, agent: str, note: str) -> bool:
        """Concept: a note handing a room message to an assistant.
        Contract: marks delivery after a successful hosted run for a note whose ordinary read defers
        confirmation, in the unit of work, and says whether the note could be confirmed.
        """


class ConversationReadPort(Protocol):
    # [DRIVING-PORT]: ConversationReadPort.read_room(request, *, assistant_page, present)
    def read_room(self, request: Poll | RoomHistory | AssistantHistory, *,
                  assistant_page: AssistantTimeline | AssistantTextPage = AssistantTextPage(0),
                  present: Callable[[Page], Result] | None = None) -> Page | Result | None:
        """Use case: R4.1.
        Concept: the messages of a room.
        Contract: in one unit of work, returns a page of the room's messages. A poll page carries
        `has_more` and the ids of its oldest and newest returned items, and refuses a room hidden from the
        caller (RoomHidden; Boundary answers 403 "No access to this thread"). A history page leaves out routing copies and recalled messages, except a guest
        history, which reads the room's channel history. For an assistant note's private room it returns
        the note with its context and the assistant's posts, through `present` when given, and marks the
        note delivered when the page includes it; it returns None when the note cannot be read or
        confirmed. BotRoomReads, guest links and the agent hub also read rooms through it.
        """

    # [DRIVING-PORT]: ConversationReadPort.read_dm(request)
    def read_dm(self, request: Poll | DirectHistory) -> Page:
        """Use case: D1.4.
        Concept: the messages of a direct conversation.
        Contract: in one unit of work, returns a page of the DM's messages. A poll page carries `has_more`
        and the ids of its oldest and newest returned items, and refuses a target hidden from the caller
        (RoomHidden). A history page leaves out routing copies and recalled messages.
        """

    def plan_thread_history(self, target: str, source: str | None, snapshot: int,
                            addressed: HistoryAnchor | None, until_id: str | None) -> ThreadHistory:
        """In one unit of work, plans the history a hosted run reads before the snapshot: the room's, or
        the DM's between source and target, and the point after which to read when `until_id` names the
        addressed message or a message of that history older than the snapshot. It reports an `until_id`
        that names no such message.
        """

    # [DRIVING-PORT]: ConversationReadPort.plan_bot_thread(target, source, snapshot, message_id, reaction, until_id, since)
    def plan_bot_thread(self, target: str, source: str | None, snapshot: int, message_id: str | None,
                        reaction: str, until_id: str | None, since: int = 0) -> BotThread:
        """Use case: R5.3.
        Concept: the thread a bot's tool call reads from a verified wake.
        Contract: in one unit of work, finds the receipt of the wake `message_id` names and plans the
        history to read before the snapshot: the room's, or the DM's between source and target, and the
        point after which to read when `until_id` names the wake's message or a message of that history
        older than the snapshot. A DM's history starts at `since`, for a bot whose name an earlier bot had. A
        wake by a reaction is not taken as the addressed message. It returns the
        receipt, or None for it, with the plan, which reports an `until_id` that names no such message.
        """

    # [DRIVING-PORT]: ConversationReadPort.complete_assistant_read(room, agent, note)
    def complete_assistant_read(self, room: str, agent: str, note: str) -> bool:
        """Use case: D3.3.
        Concept: an assistant note that reached its agent.
        Contract: in one unit of work, marks an assistant note delivered after a successful hosted run, for
        a note whose ordinary read defers confirmation, and says whether the note could be confirmed. The
        hosted runtime (app/services/hermes_agent.py) calls it.
        """

    # [DRIVING-PORT]: ConversationReadPort.take_inbox(agent, request)
    def take_inbox(self, agent: str, request: Poll) -> Page:
        """Use case: R5.2.
        Concept: the items waiting for an agent.
        Contract: in one unit of work, returns the page of the agent's inbox after the request's cursor,
        with `has_more`, the ids of its oldest and newest returned items, and the next cursor. It marks
        each assistant note on the page as delivered to its agent, so the marks are saved only when the
        page is returned: all or none. It refuses a room hidden from the caller (RoomHidden).
        Not guaranteed: an item committed late with a time before the cursor.
        """

    # [DRIVING-PORT]: ConversationReadPort.mark_read(person, markers)
    def mark_read(self, person: str, markers: dict[str, int | None]) -> tuple[dict, dict]:
        """Use case: R4.2.
        Concept: what a person has read in a room or a DM.
        Contract: in one unit of work, saves the person's read markers and returns the effective markers
        and the changed ones. A marker only moves forward, never past the server's time. The changes are
        published after the commit.
        """


class ConversationReads:
    def __init__(self, work: UnitOfWork, messages: ConversationMessages, inbox: Inbox, notes: AssistantNotes):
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
                        reaction: str, until_id: str | None, since: int = 0) -> BotThread:
        def plan():
            trigger = self.messages.signed_trigger(message_id) if message_id else None
            addressed = HistoryAnchor(trigger.timestamp, trigger.id) if trigger is not None and not reaction else None
            return BotThread(trigger, self._plan_thread_history(target, source, snapshot, addressed, until_id, since))

        return self._run(plan)

    def _plan_thread_history(self, target, source, snapshot, addressed, until_id, since=0):
        window = SnapshotHistory(snapshot, 0, 0, addressed.id if addressed is not None else None)
        request = None
        if target.startswith("channel/"):
            request = RoomHistory(target.removeprefix("channel/"), window)
        elif source and target != source:
            request = DirectHistory(source, target, window)

        after = None
        start = HistoryAnchor(since, "") if since and isinstance(request, DirectHistory) else None
        if until_id is not None:
            if addressed is not None and addressed.id == until_id:
                after = addressed
            elif request is not None and "\x00" not in until_id:
                anchor = self.messages.history_anchor(request, until_id, self._history_selection(window))
                if anchor is not None and (since if start else 0) <= anchor.timestamp < snapshot:
                    after = anchor
        return ThreadHistory(request, after, missing_until_id=until_id is not None and after is None,
                             start=start)

    def complete_assistant_read(self, room: str, agent: str, note: str) -> bool:
        return self._run(self.notes.complete_read, room, agent, note)

    def take_inbox(self, agent: str, request: Poll) -> Page:
        require_visible_poll_room(request)
        return finish_poll_page(self._run(self.inbox.after, agent, request), request, inbox=True)

    def mark_read(self, person: str, markers: dict[str, int | None]) -> tuple[dict, dict]:
        return self._run(self.messages.save_read_marker, person, markers)
