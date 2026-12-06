"""Adapt the legacy event and read-marker queries without changing their SQL."""

import logging
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.business.conversations import (
    AssistantHistory, GuestHistory, HistorySelection, Message, Page,
    Poll, RoomHistory, SnapshotHistory, UnknownHistoryCursor,
)
from app.services import read_state
from app.services.event_store import (
    After, Agent, Before, BeforeTime, Channel, ChatKind, Cursor, DirectPair, EventMatch,
    EventStore, GuestAnchor, Latest, Like, PollMatch, PollResult, PollScope,
    PollWindow, Service, Viewer, VirtualRoom, Visibility,
)

logger = logging.getLogger(__name__)


@dataclass
class ReadScope:
    store: EventStore
    head: Callable | None
    effects: list[Callable[[], None]] = field(default_factory=list)
    needs_commit: bool = False
    release_on_read: bool = False


_scope_state: ContextVar[ReadScope] = ContextVar("conversation_read_scope")


@contextmanager
def open_read_scope(session: Session, workspace_id, *, viewer=None, as_agent=False, head=None):
    authority = (Service() if viewer is None else
                 Agent(viewer) if as_agent or viewer.kind == "agent" else Viewer(viewer))
    token = _scope_state.set(ReadScope(EventStore(session, str(workspace_id), authority), head))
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


class PostgresUnitOfWork:
    """Use the request's session so legacy access checks and ports share a transaction."""

    def __init__(self, schedule):
        self.schedule = schedule

    def open(self):
        state = _scope_state.get()
        state.effects.clear()
        state.needs_commit = False
        state.release_on_read = False

    def write(self):
        _scope_state.get().needs_commit = True

    def release_read_locks(self):
        _scope_state.get().release_on_read = True

    def after_commit(self, effect):
        _scope_state.get().effects.append(effect)
        self.write()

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
        effects, state.effects = state.effects, []
        if effects:
            try:
                self.schedule(lambda: _apply_effects(effects))
            except Exception:
                logger.exception("Could not schedule conversation effects after commit")

    def rollback(self):
        state = _scope_state.get()
        state.effects.clear()
        state.needs_commit = False
        state.release_on_read = False
        state.store.db.rollback()


def _message(row):
    return Message(row.id, row.network_id, row.type, row.source, row.target,
                   row.timestamp, row.payload, row.metadata_, row.visibility)


def _page(result: PollResult):
    return Page([_message(row) for row in result.rows], result.after_position, result.head_snapshot,
                result.empty_membership, result.invalid_conversation, result.scanned_cursor, result.scanned_more)


def _scope(query: Poll):
    return PollScope(query.target, query.channel, query.conversation, query.member)


class PostgresMessages:
    def __init__(self, work: PostgresUnitOfWork):
        self.work = work

    def page(self, request, selection=HistorySelection()):
        store = _scope_state.get().store
        if isinstance(request, Poll):
            window = PollWindow(request.after, request.before, request.sort, request.limit)
            match = PollMatch(request.event_type, request.search, request.exclude_message_types, None,
                              request.hidden_targets, request.dm_addresses)
            return _page(store.read_events(_scope(request), window, match))

        scope = (Channel(request.room) if isinstance(request, RoomHistory)
                 else DirectPair(request.sender, request.recipient))
        window = request.window
        if isinstance(window, GuestHistory):
            where = EventMatch(visibility=Visibility.CHANNEL_HISTORY if selection.channel_history else Visibility.ANY)
            rows = self._guest_history(store, scope, window, where)
        else:
            match = EventMatch(
                chat=ChatKind.INCLUDING_MISSING, exclude_routing=selection.exclude_routing,
                unrecalled=selection.unrecalled,
                source=(Like("human:%"), Like("openagents:%")) if selection.participant_senders else None,
                exclude_id=window.exclude_message if isinstance(window, SnapshotHistory) else None,
            )
            if isinstance(window, SnapshotHistory):
                rows = store.read_messages(scope, BeforeTime(window.before, window.limit, window.offset), match)
            else:
                rows = store.read_messages(scope, Latest(window.limit, offset=window.offset), match)
        return Page([_message(row) for row in rows])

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


class PostgresInbox:
    def __init__(self, work: PostgresUnitOfWork):
        self.work = work

    def after(self, agent, query):
        scope = _scope_state.get()
        page = scope.store.fetch_inbox(
            agent, query.after, query.limit, query.event_type, scope=_scope(query),
            before=query.before, sort=query.sort, search=query.search, exclude_message_types=query.exclude_message_types,
            hidden_targets=query.hidden_targets, dm_addresses=query.dm_addresses, head=scope.head,
            after_commit=self.work.after_commit,
        )
        if page.scanned_cursor is not None:
            self.work.write()  # Release the source locks even if no chip changed.
        return _page(page)


class PostgresAssistantNotes:
    def __init__(self, work: PostgresUnitOfWork):
        self.work = work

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
