"""Adapt the legacy event and read-marker queries without changing their SQL."""

import asyncio
import logging
import time
from uuid import uuid4
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from inspect import iscoroutinefunction

from fastapi import HTTPException
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session, SessionTransaction

from app.business.assistant_answers import SilentAnswerReceipt
from app.business.assistant_notes import ASSISTANTS, AssistantNote, AssistantNoteRefused
from app.business.conversations import (
    AppendedMessage, AssistantHistory, AsyncEffect, DirectHistory, GuestHistory, HistoryAnchor, HistorySelection,
    Message, Page, Poll, RoomHistory, RoomUnread, SnapshotHistory, UnknownHistoryCursor,
)
from app.business.direct_messages import NO_RESPONSE
from app.business.message_delivery import delivery_key_material
from app.infrastructure.direct_message_effects import DirectPostEffects
from app.models import ApprovalRequest, Channel as ChannelRecord, CloudAgentConfig, EventRecord
from app.models import PublicShare, TimerRecord, Workspace, WorkspaceMember
from app.services import read_state, virtual_rooms
from app.services.event_store import (
    After, Agent, Before, BeforeTime, Channel, ChatKind, Cites, Cursor, DirectPair, DiscoveredChannels, EventMatch,
    EventStore, GuestAnchor, Latest, LatestEvent, Like, MessageIds, PollMatch, PollResult, PollScope,
    PollWindow, Projection, RawEventIds, ReceiptId, ReplyTo, RowConsistency, Service, Viewer, VirtualRoom, Visibility,
    Whole, WorkspaceEvents,
)
from app.services.poll_queries import stream_head


logger = logging.getLogger(__name__)
_effects = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conversation-effects")


def schedule_effects(effect):
    if iscoroutinefunction(effect):
        raise TypeError("Async conversation effects require an async scheduler")
    _effects.submit(effect)


@dataclass
class ReadScope:
    store: EventStore
    head: Callable | None
    effects: list[Callable[[], None] | AsyncEffect] = field(default_factory=list)
    needs_commit: bool = False
    release_on_read: bool = False
    schedule: Callable | None = None
    direct_effects: DirectPostEffects | None = None
    runtime_sender: str | None = None
    parent_owns_commit: bool = False
    reply_savepoint: SessionTransaction | None = None
    timer_rows: dict[str, TimerRecord] = field(default_factory=dict)
    scheduled_workspace: Workspace | None = None
    public_link_rows: dict[str, PublicShare] = field(default_factory=dict)
    public_approval_rows: dict[str, ApprovalRequest] = field(default_factory=dict)
    message_rows: dict[str, EventRecord] = field(default_factory=dict)
    assistant_completion_agents: set[str] = field(default_factory=set)
    assistant_answer_room: virtual_rooms.VirtualRoom | None = None


_scope_state: ContextVar[ReadScope] = ContextVar("conversation_read_scope")


@contextmanager
def open_read_scope(session: Session, workspace_id, *, viewer=None, as_agent=False, head=None, schedule=None,
                    direct_effects=None, runtime_sender=None, parent_owns_commit=False):
    authority = (Service() if viewer is None else
                 Agent(viewer) if as_agent or viewer.kind == "agent" else Viewer(viewer))
    token = _scope_state.set(ReadScope(EventStore(session, str(workspace_id), authority), head, schedule=schedule,
                                       direct_effects=direct_effects, runtime_sender=runtime_sender,
                                       parent_owns_commit=parent_owns_commit))
    try:
        yield
    finally:
        _scope_state.reset(token)


def _apply_effects(effects):
    for effect in effects:
        try:
            effect()
        except Exception:
            logger.exception("Conversation effect failed after commit")


async def _apply_async_effects(effects):
    for effect in effects:
        try:
            if isinstance(effect, AsyncEffect):
                await effect.run()
            else:
                await asyncio.to_thread(effect)
        except Exception:
            logger.exception("Conversation effect failed after commit")


def _schedule_effects(schedule, effects):
    if effects:
        try:
            if any(isinstance(effect, AsyncEffect) for effect in effects):
                async def run_effects():
                    await _apply_async_effects(effects)

                schedule(run_effects)
            else:
                schedule(lambda: _apply_effects(effects))
        except Exception:
            logger.exception("Could not schedule conversation effects after commit")


@event.listens_for(Session, "after_commit")
def _schedule_caller_effects(session):
    if not session.in_nested_transaction():
        for schedule, effect in session.info.pop("conversation_caller_effects", ()):
            _schedule_effects(schedule, (effect,))


@event.listens_for(Session, "after_transaction_end")
def _clear_caller_effects(session, transaction):
    if transaction.parent is None:
        session.info.pop("conversation_caller_effects", None)
        session.info.pop("message_notices", None)


class PostgresUnitOfWork:
    """Use the request's session so legacy access checks and ports share a transaction."""

    def __init__(self, schedule):
        self.schedule = schedule

    def open(self):
        state = _scope_state.get()
        state.effects.clear()
        state.needs_commit = False
        state.release_on_read = False
        if state.runtime_sender is not None:
            # Generated media can already be staged in the runtime's session.
            state.reply_savepoint = state.store.db.begin_nested()

    def write(self):
        _scope_state.get().needs_commit = True

    def release_read_locks(self):
        _scope_state.get().release_on_read = True

    def after_commit(self, effect):
        state = _scope_state.get()
        if state.parent_owns_commit:
            self.after_caller_commit(effect)
            return
        state.effects.append(effect)
        self.write()

    def after_caller_commit(self, effect):
        """Stage an effect when a legacy caller still owns the session commit."""
        state = _scope_state.get()
        state.store.db.info.setdefault("conversation_caller_effects", []).append((state.schedule or self.schedule, effect))

    def commit(self):
        # A plain history or inbox poll shares the caller's read-only session.
        state = _scope_state.get()
        if state.needs_commit:
            try:
                state.store.db.commit()
            except Exception:
                state.effects.clear()
                raise
            state.needs_commit = False
        elif state.release_on_read:
            # Confirmation can lock the anchor and discover there is nothing
            # to save. Release that lock even if the caller keeps its session.
            state.store.db.rollback()
        state.release_on_read = False
        state.reply_savepoint = None
        effects, state.effects = state.effects, []
        _schedule_effects(state.schedule or self.schedule, effects)

    def rollback(self):
        state = _scope_state.get()
        state.effects.clear()
        state.needs_commit = False
        state.release_on_read = False
        db = state.store.db
        if state.reply_savepoint is not None and db.get_nested_transaction() is state.reply_savepoint:
            state.reply_savepoint.rollback()
        else:
            db.rollback()
        state.reply_savepoint = None


def _message(row):
    return Message(row.id, row.network_id, row.type, row.source, row.target,
                   row.timestamp, row.payload, row.metadata_, row.visibility)


def _event_row(message: Message, workspace_id, timestamp) -> EventRecord:
    return EventRecord(id=message.id, network_id=workspace_id, type=message.type,
                       source=message.source, target=str(message.target), payload=message.payload,
                       metadata_=message.metadata, timestamp=timestamp, visibility=message.visibility)


def _page(result: PollResult):
    return Page([_message(row) for row in result.rows], result.after_position, result.head_snapshot,
                result.empty_membership, result.invalid_conversation, result.scanned_cursor, result.scanned_more)


def _scope(query: Poll):
    return PollScope(query.target, query.channel, query.conversation, query.member)


def _history_scope(request: RoomHistory | DirectHistory) -> Channel | DirectPair:
    return Channel(request.room) if isinstance(request, RoomHistory) else DirectPair(request.sender, request.recipient)


def _history_match(window, selection: HistorySelection) -> EventMatch:
    return EventMatch(
        chat=ChatKind.INCLUDING_MISSING, exclude_routing=selection.exclude_routing,
        unrecalled=selection.unrecalled,
        source=(Like("human:%"), Like("openagents:%")) if selection.participant_senders else None,
        exclude_id=window.exclude_message if isinstance(window, SnapshotHistory) else None,
    )


def stage_quiet_room_notice(db, workspace_id, target, text, kind, *, message_id):
    """Flush a quiet explanation before the parent post orders and publishes it."""
    event_id = str(uuid4())
    timestamp = int(time.time() * 1000)
    try:
        row = EventRecord(
            id=event_id, network_id=workspace_id, type="workspace.message.posted",
            source="system:workspace", target=target, timestamp=timestamp, visibility="channel",
            payload={"content": text, "message_type": "chat", "sender_type": "system", "sender_name": "System"},
            metadata_={"target_agents": [NO_RESPONSE], "system_notice": kind},
        )
        db.add(row)
        db.flush()
        db.info.setdefault("message_notices", {}).setdefault(message_id, []).append(row)
    except Exception:
        logging.getLogger("app.services.room_notices").exception("Could not persist room notice")


class PostgresMessages:
    def __init__(self, work: PostgresUnitOfWork):
        self.work = work

    def get(self, message_id: str, *, lock: bool = False) -> Message | None:
        scope = _scope_state.get()
        store = EventStore(scope.store.db, scope.store.workspace_id, Service())
        consistency = RowConsistency.FOR_UPDATE_REFRESH if lock else RowConsistency.SNAPSHOT
        row = store.get_events(RawEventIds((message_id,)), consistency).get(message_id)
        if row is None:
            return None
        if lock:
            scope.message_rows[message_id] = row
        return _message(row)

    def citing(self, message_id: str) -> tuple[Message, ...]:
        scope = _scope_state.get()
        store = EventStore(scope.store.db, scope.store.workspace_id, Service())
        rows = store.read_events(WorkspaceEvents(), Whole(), EventMatch(relation=Cites(message_id)))
        scope.message_rows.update((row.id, row) for row in rows)
        return tuple(_message(row) for row in rows)

    def rewrite(self, messages: tuple[Message, ...]) -> None:
        scope = _scope_state.get()
        missing = tuple(message.id for message in messages if message.id not in scope.message_rows)
        if missing:
            store = EventStore(scope.store.db, scope.store.workspace_id, Service())
            scope.message_rows.update(store.get_events(RawEventIds(missing)))
        # Use the rows already read so unchanged citing-reply payloads are not updated.
        for message in messages:
            row = scope.message_rows[message.id]
            row.payload = message.payload
            row.metadata_ = message.metadata
        self.work.write()

    def claim_key(self, source: str, key: str) -> None:
        from app.services.message_delivery import claim_delivery_key

        store = _scope_state.get().store
        claim_delivery_key(store.db, delivery_key_material(store.workspace_id, source, key))

    def append(self, message: Message) -> AppendedMessage:
        # A slow routing decision must not save the message behind a reader's cursor.
        timestamp = max(message.timestamp or 0, int(time.time() * 1000))
        return self._append(message, timestamp)

    def stage_notice(self, room_name, notice, *, trigger_id):
        store = _scope_state.get().store
        stage_quiet_room_notice(store.db, store.workspace_id, f"channel/{room_name}", notice.text, notice.kind,
                                message_id=trigger_id)

    def append_notice(self, message: Message) -> AppendedMessage:
        return self._append(message, message.timestamp)

    def _append(self, message: Message, timestamp: int) -> AppendedMessage:
        store = _scope_state.get().store
        db = store.db
        row = _event_row(message, store.workspace_id, timestamp)
        db.add(row)
        notices = db.info.get("message_notices", {}).pop(message.id, ())
        for notice in notices:
            if notice.timestamp is not None and notice.timestamp <= timestamp:
                notice.timestamp = timestamp + 1
        db.flush()

        if message.target.startswith("channel/"):
            db.execute(
                update(ChannelRecord)
                .where(ChannelRecord.workspace_id == store.workspace_id,
                       ChannelRecord.name == message.target.removeprefix("channel/"))
                .values(last_event_at=timestamp)
            )
            db.flush()
        self.work.write()
        return AppendedMessage(_message(row), tuple(_message(notice) for notice in notices))

    def append_history(self, message: Message) -> None:
        store = _scope_state.get().store
        store.db.add(_event_row(message, store.workspace_id, message.timestamp))
        self.work.write()

    def page(self, request, selection=HistorySelection()):
        store = _scope_state.get().store
        if isinstance(request, Poll):
            window = PollWindow(request.after, request.before, request.sort, request.limit)
            match = PollMatch(request.event_type, request.search, request.exclude_message_types, None,
                              request.hidden_targets, request.dm_addresses)
            return _page(store.read_events(_scope(request), window, match))

        scope = _history_scope(request)
        window = request.window
        if isinstance(window, GuestHistory):
            where = EventMatch(visibility=Visibility.CHANNEL_HISTORY if selection.channel_history else Visibility.ANY)
            rows = self._guest_history(store, scope, window, where)
        else:
            match = _history_match(window, selection)
            if isinstance(window, SnapshotHistory):
                after = Cursor(window.after.timestamp, window.after.id) if window.after is not None else None
                rows = store.read_messages(scope, BeforeTime(window.before, window.limit, window.offset, after), match)
            else:
                rows = store.read_messages(scope, Latest(window.limit, offset=window.offset), match)
        return Page([_message(row) for row in rows])

    def history_anchor(self, request: RoomHistory | DirectHistory, message_id: str,
                       selection: HistorySelection) -> HistoryAnchor | None:
        store = _scope_state.get().store
        lookup = MessageIds((message_id,), _history_scope(request), _history_match(request.window, selection))
        row = store.get_events(lookup).get(message_id)
        return HistoryAnchor(row.timestamp, row.id) if row is not None else None

    def signed_trigger(self, message_id: str) -> Message | None:
        row = _scope_state.get().store.get_events(ReceiptId(message_id)).get(message_id)
        return _message(row) if row is not None else None

    def _guest_history(self, store, scope: Channel, query: GuestHistory, where):
        event_id = query.before or query.after
        if not event_id:
            return store.read_messages(scope, Latest(query.limit), where)
        anchor = store.get_events(GuestAnchor(event_id)).get(event_id)
        if anchor is None or anchor.target != scope.target:
            raise UnknownHistoryCursor("Unknown 'before' message" if query.before else "Unknown 'after' message")
        cursor = Cursor(anchor.timestamp, anchor.id)
        window = Before(cursor, query.limit) if query.before else After(cursor, query.limit)
        return store.read_messages(scope, window, where)

    def save_read_marker(self, person, markers):
        self.work.write()
        store = _scope_state.get().store
        workspace = store.workspace_id
        effective, changed = read_state.stage_markers(store.db, workspace, person, markers)
        self.work.after_commit(lambda: read_state.publish_changes(workspace, person, changed))
        return effective, changed

    def read_markers(self, person):
        store = _scope_state.get().store
        return read_state.stored_markers(store.db, store.workspace_id, person)

    def latest_per_room(self, type_prefix, hidden_rooms, dm_addresses):
        store = _scope_state.get().store
        rows = EventStore(store.db, store.workspace_id, Service()).read_latest_by_room(
            DiscoveredChannels(), LatestEvent(type_prefix, hidden_rooms, dm_addresses))
        return {row.target.replace("channel/", "", 1): Message(
            row.id, row.network_id, row.type, row.source, row.target, row.timestamp,
            row.payload, row.metadata, row.visibility) for row in rows}

    def room_activity(self, markers, viewer_email, cutoff, cap):
        store = _scope_state.get().store
        activity = EventStore(store.db, store.workspace_id, Service()).read_room_activity(
            markers, viewer_email, cutoff, cap)
        return {name: RoomUnread(**values) for name, values in activity.items()}


class PostgresInbox:
    def __init__(self, work: PostgresUnitOfWork):
        self.work = work

    def after(self, agent, query):
        scope = _scope_state.get()

        def head():
            return stream_head(scope.store.db, scope.store.workspace_id, query.event_type, query.channel, query.target)

        page = scope.store.fetch_inbox(
            agent, query.after, query.limit, query.event_type, scope=_scope(query),
            before=query.before, sort=query.sort, search=query.search, exclude_message_types=query.exclude_message_types,
            hidden_targets=query.hidden_targets, dm_addresses=query.dm_addresses, head=scope.head or head,
            after_commit=self.work.after_commit,
        )
        if page.scanned_cursor is not None:
            self.work.write()  # Release the source locks even if no chip changed.
        return _page(page)


class PostgresAssistantNotes:
    def __init__(self, work: PostgresUnitOfWork):
        self.work = work

    def reachable(self, agent_names):
        scope = _scope_state.get()
        store = scope.store
        rows = store.db.execute(select(
            WorkspaceMember.agent_name, WorkspaceMember.agent_type, CloudAgentConfig.provider, CloudAgentConfig.status,
        ).outerjoin(CloudAgentConfig, (CloudAgentConfig.workspace_id == WorkspaceMember.workspace_id)
                    & (CloudAgentConfig.agent_name == WorkspaceMember.agent_name)).where(
            WorkspaceMember.workspace_id == store.workspace_id, WorkspaceMember.agent_name.in_(agent_names),
        )).all()
        # Use the same runtime snapshot for the new note's confirmation mode.
        scope.assistant_completion_agents = {name for name, _, provider, status in rows
                                             if status == "active" and provider in ("hermes", "changbot")}
        return {name for name, agent_type, provider, status in rows
                if (status == "active" and provider in ("hermes", "changbot", "grokbot", "dots"))
                or (provider is None and not (agent_type or "").startswith("cloud:"))}

    def live(self, source_id, agent):
        store = _scope_state.get().store
        try:
            room = virtual_rooms.find_source_attempt(store.workspace_id, source_id, agent)
        except HTTPException as exc:
            raise AssistantNoteRefused(exc.status_code, exc.detail) from exc
        return self._note(room) if room is not None else None

    def save(self, draft):
        scope = _scope_state.get()
        store = scope.store
        source = draft.source
        agent = draft.agent.agent_name
        chip = ((source.metadata or {}).get(ASSISTANTS) or {}).get(agent) or {}
        previous_deadline = chip.get("pending_until", 0)
        created = max(virtual_rooms.now_ms(), previous_deadline - virtual_rooms.LIFETIME_MS + 1)
        room = virtual_rooms.VirtualRoom(
            name=virtual_rooms.new_name(source.id, agent), source=source.target.removeprefix("channel/"),
            anchor=source.id, owner=draft.owner, bot=agent, note=str(uuid4()), created=created,
            confirm_on_completion=agent in scope.assistant_completion_agents,
        )
        try:
            if not virtual_rooms.save(store.workspace_id, room, create=True):
                return None
        except HTTPException as exc:
            raise AssistantNoteRefused(exc.status_code, exc.detail) from exc
        note = self._note(room)
        scope.message_rows[source.id].metadata_ = draft.marked_source(note).metadata
        store.db.add(_event_row(draft.message(note), store.workspace_id, note.created))
        self.work.write()
        return note

    @staticmethod
    def _note(room):
        return AssistantNote(room.note, room.name, room.source, room.anchor, room.owner, room.bot,
                             room.created, room.expires, room.confirm_on_completion)

    def note(self, room, agent, *, lock=False):
        scope = _scope_state.get()
        try:
            current, _ = scope.store.virtual_source(room, agent, lock=lock)
        except HTTPException as exc:
            raise AssistantNoteRefused(exc.status_code, exc.detail) from exc
        scope.assistant_answer_room = current
        return self._note(current) if current is not None else None

    def answered(self, note):
        scope = _scope_state.get()
        if scope.assistant_answer_room.answered:
            return True
        source = f"openagents:{note.agent}"
        return scope.store.read_events(
            DirectPair(source, f"human:{note.owner}"), Whole(),
            EventMatch(type="workspace.message.posted", source=source, relation=ReplyTo(note.id)),
            Projection.EXISTS,
        )

    def receipt(self, room, agent, receipt_id):
        store = _scope_state.get().store
        fingerprint = store.virtual_receipt(f"channel/{room}", agent, receipt_id)
        return SilentAnswerReceipt(receipt_id, fingerprint) if fingerprint is not None else None

    def touch(self, note, *, receipt=None):
        scope = _scope_state.get()
        room = scope.assistant_answer_room
        if receipt is not None and receipt.fingerprint is not None:
            scope.store.save_virtual_receipt(room, receipt.id, receipt.fingerprint)
        try:
            touched = virtual_rooms.touch(scope.store.workspace_id, room, answered=receipt is not None)
        except HTTPException as exc:
            raise AssistantNoteRefused(exc.status_code, exc.detail) from exc
        if touched is not None:
            self.work.write()
        return touched is not None

    def finish(self, note, outcome):
        scope = _scope_state.get()
        reply = outcome.message
        stored = {"id": reply.id, "type": reply.type, "source": reply.source, "payload": reply.payload,
                  "metadata_": reply.metadata, "timestamp": reply.timestamp, "visibility": "channel"}
        virtual_rooms.finish_activity(scope.store.db, scope.store.workspace_id, scope.assistant_answer_room,
                                      {"event": stored}, answered=True, close=outcome.failed)

    def read(self, request: AssistantHistory):
        store = _scope_state.get().store
        history = store.read_virtual_history(VirtualRoom(request.room), request.before, request.after)
        if history is None:
            return Page([])
        rows, note = history
        return Page([_message(row) for row in rows], private_note=_message(note))

    def mark_delivered(self, room, note):
        store = _scope_state.get().store
        agent = store.authority.principal.agent_name
        self.work.release_read_locks()
        return store.confirm_virtual_read(room, agent, note, after_commit=self.work.after_commit)

    def complete_read(self, room, agent, note):
        self.work.release_read_locks()
        return _scope_state.get().store.confirm_virtual_read(
            room, agent, note, completed=True, after_commit=self.work.after_commit,
        )
