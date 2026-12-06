"""Adapt the legacy event and read-marker queries without changing their SQL."""

import logging
from collections.abc import Callable

from sqlalchemy.orm import Session

from app.business.conversations import (
    AssistantHistory, DirectHistory, GuestHistory, LatestHistory, Message, Page,
    Poll, RoomHistory, SnapshotHistory, UnknownHistoryCursor,
)
from app.services import read_state
from app.services.event_store import (
    After, Before, BeforeTime, Channel, ChatKind, Cursor, DirectPair, EventMatch,
    EventStore, GuestAnchor, Latest, Like, PollMatch, PollResult, PollScope,
    PollWindow, VirtualRoom, Visibility,
)

logger = logging.getLogger(__name__)


class PostgresUnitOfWork:
    """Use the request's session so legacy access checks and ports share a transaction."""

    def __init__(self, session: Session):
        self.session = session
        self._effects: list[Callable[[], None]] = []
        self._needs_commit = False

    def open(self):
        self._effects.clear()
        self._needs_commit = False

    def write(self):
        self._needs_commit = True

    def after_commit(self, effect):
        self._effects.append(effect)
        self.write()

    def commit(self):
        # A plain history or inbox poll shares the caller's read-only session.
        if self._needs_commit:
            self.session.commit()
        effects, self._effects = self._effects, []
        for effect in effects:
            try:
                effect()
            except Exception:
                logger.exception("Conversation effect failed after commit")

    def rollback(self):
        self._effects.clear()
        self.session.rollback()


def _message(row):
    return Message(row.id, row.network_id, row.type, row.source, row.target,
                   row.timestamp, row.payload, row.metadata_, row.visibility)


def _page(result: PollResult):
    return Page([_message(row) for row in result.rows], result.after_position, result.head_snapshot,
                result.empty_membership, result.invalid_conversation, result.scanned_cursor, result.scanned_more)


def _scope(query: Poll):
    return PollScope(query.target, query.channel, query.conversation, query.member)


class PostgresMessages:
    def __init__(self, work: PostgresUnitOfWork, store: EventStore):
        self.work = work
        self.store = store

    def page(self, request):
        if isinstance(request, Poll):
            window = PollWindow(request.after, request.before, request.sort, request.limit)
            match = PollMatch(request.event_type, request.search, request.exclude_message_types, None,
                              request.hidden_targets, request.dm_addresses)
            return _page(self.store.read_events(_scope(request), window, match))
        if isinstance(request, AssistantHistory):
            history = self.store.read_virtual_history(VirtualRoom(request.room), request.before, request.after)
            if history is None:
                return Page([])
            rows, note = history
            return Page([_message(row) for row in rows], private_note=_message(note))

        scope = (Channel(request.room) if isinstance(request, RoomHistory)
                 else DirectPair(request.sender, request.recipient))
        window = request.window
        if isinstance(window, GuestHistory):
            rows = self._guest_history(scope, window)
        else:
            match = EventMatch(chat=ChatKind.INCLUDING_MISSING, exclude_routing=True, unrecalled=True)
            if isinstance(window, SnapshotHistory):
                match = EventMatch(chat=ChatKind.INCLUDING_MISSING, exclude_routing=True, unrecalled=True,
                                   source=(Like("human:%"), Like("openagents:%")), exclude_id=window.exclude_message)
                rows = self.store.read_messages(scope, BeforeTime(window.before, window.limit, window.offset), match)
            else:
                rows = self.store.read_messages(scope, Latest(window.limit, offset=window.offset), match)
        return Page([_message(row) for row in rows])

    def _guest_history(self, scope: Channel, query: GuestHistory):
        where = EventMatch(visibility=Visibility.CHANNEL_HISTORY)
        event_id = query.before or query.after
        if not event_id:
            return self.store.read_messages(scope, Latest(query.limit), where)
        anchor = self.store.get_events(GuestAnchor(event_id)).get(event_id)
        if anchor is None or anchor.target != scope.target:
            raise UnknownHistoryCursor("Unknown 'before' message" if query.before else "Unknown 'after' message")
        cursor = Cursor(anchor.timestamp, anchor.id)
        window = Before(cursor, query.limit) if query.before else After(cursor, query.limit)
        return self.store.read_messages(scope, window, where)

    def save_read_marker(self, person, markers):
        self.work.write()
        workspace = self.store.workspace_id
        effective, changed = read_state.stage_markers(self.work.session, workspace, person, markers)
        self.work.after_commit(lambda: read_state.publish_changes(workspace, person, changed))
        return effective, changed


class PostgresInbox:
    def __init__(self, work: PostgresUnitOfWork, store: EventStore, head):
        self.work = work
        self.store = store
        self.head = head

    def after(self, agent, query):
        page = self.store.fetch_inbox(
            agent, query.after, query.limit, query.event_type, scope=_scope(query),
            before=query.before, sort=query.sort, search=query.search, exclude_message_types=query.exclude_message_types,
            hidden_targets=query.hidden_targets, dm_addresses=query.dm_addresses, head=self.head,
            after_commit=self.work.after_commit,
        )
        if page.scanned_cursor is not None:
            self.work.write()  # Release the source locks even if no chip changed.
        return _page(page)
