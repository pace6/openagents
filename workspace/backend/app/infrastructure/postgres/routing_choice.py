"""Read and record a pending routing choice in the request's session."""

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from openagents.core.onm_events import Event
from sqlalchemy import select

from app.access import verify_workspace_access
from app.business.room_messages import RoomAddress, RoomPostMessage
from app.infrastructure.postgres.conversations import _message, _scope_state
from app.infrastructure.postgres.request_rights import room_request_access
from app.models import Channel, ChannelMember, Workspace, WorkspaceMember
from app.services.event_store import (
    POSTED, ChatKind, EventMatch, ExactTarget, Latest, Like, RowConsistency,
)


@dataclass
class ChoiceEntry:
    """Who is choosing, with the credentials they signed in with."""
    token: str | None
    bearer: str | None
    defer: Callable


_entry: ContextVar[ChoiceEntry] = ContextVar("routing_choice_entry")


@contextmanager
def open_routing_choice_scope(open_room_scope, db, workspace_id, *, token, bearer, defer, schedule):
    """One request's choice. The copy is staged as the request's own room post would be."""
    entry = _entry.set(ChoiceEntry(token, bearer, defer))
    try:
        with open_room_scope(db, workspace_id, schedule=schedule, parent_owns_commit=True,
                             token=token, bearer=bearer, collect_notices=True):
            yield
    finally:
        _entry.reset(entry)


def defer(effect, *args) -> None:
    """Run after the response, as the request's background task."""
    _entry.get().defer(effect, *args)


class PostgresRoutingChoiceFacts:
    def _db(self):
        store = _scope_state.get().store
        return store.db, store.workspace_id

    def in_room(self, room, agent):
        db, _ = self._db()
        return db.get(ChannelMember, (room.id, agent)) is not None

    def room_request_access(self, workspace, room, agent, email):
        db, _ = self._db()
        # Temporary until 2b moves the guest rights that need the ORM roster and capabilities.
        channel = db.get(Channel, room.id)
        member = db.get(WorkspaceMember, (str(workspace), agent.agent_name))
        if channel is None or member is None:
            return "no"
        return room_request_access(db, workspace, channel, member, email)

    def latest_human_message(self, target):
        store = _scope_state.get().store
        record = next(iter(store.read_events(
            ExactTarget(target), Latest(1), EventMatch(type=POSTED, source=Like("human:%"), chat=ChatKind.INCLUDING_MISSING),
            consistency=RowConsistency.REFRESH,
        )), None)
        return _message(record) if record is not None else None

    def may_post(self):
        db, workspace_id = self._db()
        entry = _entry.get()
        authorization = f"Bearer {entry.bearer}" if entry.bearer else None
        return verify_workspace_access(db.get(Workspace, workspace_id), entry.token, authorization, db=db,
                                       min_role="member")

    def save_choice(self, original, choice):
        record = _scope_state.get().message_rows[original.id]
        record.metadata_ = {**(record.metadata_ or {}), "routing_choice": choice}

    def draft(self, source, target, visibility, payload, metadata):
        _, workspace_id = self._db()
        event = Event(type=POSTED, source=source, target=target, visibility=visibility,
                      payload=payload, metadata=metadata)
        return RoomPostMessage(event.id, str(workspace_id), event.type, event.source, RoomAddress(event.target),
                               event.timestamp, event.payload, event.metadata, event.visibility)
