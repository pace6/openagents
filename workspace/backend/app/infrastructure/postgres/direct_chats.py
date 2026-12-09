"""DM pair totals and personal DM preferences, with today's caches and SQL."""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.business.direct_chats import (
    ConversationsWarming, DmPreference, PairDetail, PairPreview, PairTotal, session_key,
)
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, _scope_state
from app.models import DirectThreadLink, DirectThreadPreference
from app.services.event_store import ConversationDetails


class PostgresConversationTotals:
    """The incremental workspace summary (services/dm_summary.py) and the
    event store's detail queries; caches, rebuild locks and pair-summary modes
    unchanged."""

    def pairs(self):
        from app.services.dm_summary import SummaryWarmingError, workspace_pairs
        from app.services.poll_queries import dm_generation, dm_rewrite_generation

        store = _scope_state.get().store
        workspace = store.workspace_id
        try:
            totals = workspace_pairs(store.db, workspace, dm_generation(workspace), dm_rewrite_generation(workspace))
        except SummaryWarmingError as exc:
            raise ConversationsWarming(str(exc)) from exc
        return tuple(PairTotal(a, b, ts, n) for (a, b), (ts, n) in totals.items())

    def details(self, pairs, addresses, markers):
        from app.services.unread_window import unread_cutoff_ms

        store = _scope_state.get().store
        latest, unread = store.list_conversations(ConversationDetails(list(pairs), dict(markers), addresses,
                                                                      unread_cutoff_ms()))
        out = {}
        for (a, b), row in latest.items():
            payload = row.payload or {}
            out[session_key(a, b)] = PairDetail(PairPreview(payload.get("content", ""), row.source, row.timestamp),
                                                unread.get((a, b), 0))
        return out


class PostgresDirectPreferences:
    def __init__(self, work: PostgresUnitOfWork):
        self.work = work

    def for_person(self, person):
        store = _scope_state.get().store
        return {key: DmPreference(pref.pinned, pref.starred) for key, pref in store.db.execute(
            select(DirectThreadLink.session_key, DirectThreadPreference).join(
                DirectThreadPreference, DirectThreadPreference.thread_id == DirectThreadLink.id
            ).where(DirectThreadLink.workspace_id == store.workspace_id, DirectThreadPreference.user_email == person)
        ).all()}

    def save(self, person, pair, change):
        self.work.write()
        store = _scope_state.get().store
        db = store.db
        thread_id = db.execute(select(DirectThreadLink.id).where(
            DirectThreadLink.workspace_id == store.workspace_id, DirectThreadLink.session_key == pair)).scalar_one()
        key = {"thread_id": thread_id, "user_email": person}
        pref = db.get(DirectThreadPreference, key)
        if pref is None:
            try:
                with db.begin_nested():
                    pref = DirectThreadPreference(**key)
                    db.add(pref)
                    db.flush()
            except IntegrityError:
                pref = db.get(DirectThreadPreference, key)
        if change.pinned is not None:
            pref.pinned = change.pinned
        if change.starred is not None:
            pref.starred = change.starred
        db.flush()
        return DmPreference(pref.pinned, pref.starred)
