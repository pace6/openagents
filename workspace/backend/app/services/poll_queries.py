"""Indexed event polling and short-lived, commit-invalidated stream heads."""
import json
import re
import time
import uuid

from sqlalchemy import event
from sqlalchemy.orm import Session

from app import cache
from app.models import EventRecord
from app.services.event_store_sql import (
    POLL_PREFIXES as POLL_PREFIXES, _TYPES_SKIP_SCAN as _TYPES_SKIP_SCAN, event_type_filter as event_type_filter,
)


def _like_prefix_regex(prefix):
    # SQL LIKE semantics for `prefix%`: '_' matches one character, '%' any run.
    out = []
    for ch in prefix:
        out.append('.' if ch == '_' else '.*' if ch == '%' else re.escape(ch))
    return re.compile(''.join(out), re.S)



def workspace_types_matching(db, workspace_id, prefix):
    """Event types present in the workspace that `type LIKE prefix%` matches.

    A recursive skip scan over (network_id, type) costs one index probe per
    distinct type (about 20) instead of reading the workspace's events. Polls
    then filter with type IN (...) and can range-scan (network_id, type,
    timestamp); a LIKE with a bound parameter cannot, so a poll for a rare
    type used to read every heartbeat event in the workspace.
    """
    from app.services.event_store import EventStore, Service

    rows = EventStore(db, workspace_id, Service())._distinct_types()
    pattern = _like_prefix_regex(prefix)
    return sorted(t for t in rows if pattern.match(t))


def _generation_key(workspace_id):
    return 'v1events:head-generation:' + str(workspace_id)


def _dm_generation_key(workspace_id):
    return 'v1events:dm-generation:' + str(workspace_id)


def poll_generation(workspace_id):
    """Current event-write generation of *workspace_id* (changes on every
    committed event write). Poll caches fold it into their keys so a page
    cached before a write is never served after it, whatever the filter."""
    return (cache.get_bytes(_generation_key(workspace_id)) or b'0').hex()


DM_GENERATION_TTL_SECONDS = 7 * 24 * 3600


def dm_generation(workspace_id):
    """Like poll_generation, but changes only on writes that can alter direct
    message history, so DM summaries survive a busy workspace's channel traffic.

    A missing key (never written, expired or evicted) gets a fresh random value
    instead of a fixed default, so an entry cached under an older generation can
    never become current again; callers may cache for longer than this TTL.
    """
    key = _dm_generation_key(workspace_id)
    value = cache.get_bytes(key)
    if value is None:
        value = uuid.uuid4().hex.encode()
        cache.set_bytes(key, value, DM_GENERATION_TTL_SECONDS)
    return value.hex()


def _dm_rewrite_generation_key(workspace_id):
    return 'v1events:dm-rewrite-generation:' + str(workspace_id)


def dm_rewrite_generation(workspace_id):
    """Changes only when existing DM history may have been edited or deleted
    (not on appends), so incremental DM summaries know when to rebuild."""
    key = _dm_rewrite_generation_key(workspace_id)
    value = cache.get_bytes(key)
    if value is None:
        value = uuid.uuid4().hex.encode()
        cache.set_bytes(key, value, DM_GENERATION_TTL_SECONDS)
    return value.hex()


def _was_or_is_dm(row):
    from sqlalchemy import inspect
    added, unchanged, deleted = inspect(row).attrs.visibility.history
    return 'direct' in [*(added or ()), *(unchanged or ()), *(deleted or ())] or row.visibility == 'direct'


def _may_change_dms(row, is_new):
    # Edits and deletes are rare; treat any of them as a possible DM change
    # rather than reasoning about which attributes moved.
    return not is_new or (row.visibility == 'direct' and row.type == 'workspace.message.posted')


@event.listens_for(Session, 'before_flush')
def _remember_event_writes(session, flush_context, instances):
    for row in session.new.union(session.dirty).union(session.deleted):
        if isinstance(row, EventRecord):
            session.info.setdefault('poll_head_workspaces', set()).add(str(row.network_id))
            is_new = row in session.new
            if _may_change_dms(row, is_new):
                session.info.setdefault('dm_workspaces', set()).add(str(row.network_id))
            if not is_new and _was_or_is_dm(row):
                session.info.setdefault('dm_rewrite_workspaces', set()).add(str(row.network_id))


@event.listens_for(Session, 'after_commit')
def _invalidate_committed_heads(session):
    if session.in_nested_transaction():
        return
    for workspace_id in session.info.pop('poll_head_workspaces', set()):
        # A generation prevents a query started before the commit from later
        # repopulating the current cache with an obsolete head. All ORM event
        # writers are covered, including those publishing before commit.
        cache.set_bytes(_generation_key(workspace_id), uuid.uuid4().hex.encode(), 60)
    for workspace_id in session.info.pop('dm_workspaces', set()):
        cache.set_bytes(_dm_generation_key(workspace_id), uuid.uuid4().hex.encode(), DM_GENERATION_TTL_SECONDS)
    for workspace_id in session.info.pop('dm_rewrite_workspaces', set()):
        cache.set_bytes(_dm_rewrite_generation_key(workspace_id), uuid.uuid4().hex.encode(), DM_GENERATION_TTL_SECONDS)


@event.listens_for(Session, 'after_rollback')
def _discard_rolled_back_heads(session):
    if not session.in_nested_transaction():
        session.info.pop('poll_head_workspaces', None)
        session.info.pop('dm_workspaces', None)
        session.info.pop('dm_rewrite_workspaces', None)


# How long an event may take between its timestamp and becoming visible to
# other polls (persistence restamps it, the request commits soon after).
# Polls never jump their cursor into this window; re-reading it is harmless,
# connectors drop duplicates by id.
HEAD_SETTLE_MS = 5000


def stream_head(db, workspace_id, prefix, channel=None, target=None):
    from app.services.event_store import EventStore, Service, StreamScope

    return EventStore(db, workspace_id, Service()).find_stream_head(StreamScope(channel, target), prefix)


def resume_cursor(head, newest, incoming):
    # A cached head may predate the message query. Never move backward from a
    # returned event or valid incoming cursor. At equal timestamps prefer the
    # DB-ordered position, avoiding a Python-vs-PostgreSQL collation mismatch.
    position = newest or incoming
    if head and (not position or head['timestamp'] > position['timestamp']):
        position = head
    return position['id'] if position else None


# Agent wake-up publishing hooks live next to these poll-cache hooks and must be
# registered wherever events are written (see app/services/agent_stream.py).
from app.services import agent_stream as _agent_stream  # noqa: E402,F401
