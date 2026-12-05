"""Viewer-specific thread unread counts and agent-reply attribution."""
import json
from app.services.event_store import EventStore, ExactTarget, Latest, MessageIds, Order, Service
from app.services.message_identity import human_sender_email
from app.services.unread_window import unread_cutoff_ms
from app.services.event_store_sql import _unread_summary_query as _unread_summary_query


def read_markers(raw):
    if not raw:
        return {}
    markers = json.loads(raw)
    if not isinstance(markers, dict) or len(markers) > 200:
        raise ValueError('Invalid read markers')
    if any(not isinstance(k, str) or type(v) is not int or not 0 <= v <= 9007199254740991 for k, v in markers.items()):
        raise ValueError('Invalid read markers')
    return markers


def sender_email(event):
    source = event.source or ''
    if not source.startswith('human:'):
        return None
    identity = source.removeprefix('human:').strip().lower()
    return identity if '@' in identity else human_sender_email(event.payload, event.metadata_)


def reply_requester(db, workspace_id, source, target, metadata):
    """Prefer an explicit reply parent; legacy adapters use the latest routed request.

    Human-only interjections never replace the person who asked this agent.
    Unknown attribution stays unknown rather than notifying every participant.
    """
    store = EventStore(db, workspace_id, Service())
    scope = ExactTarget(target)
    parent_id = (metadata or {}).get('in_reply_to')
    if parent_id:
        parent = store.get_events(MessageIds((parent_id,), scope)).get(parent_id)
        if parent:
            return sender_email(parent) or (parent.metadata_ or {}).get('requester_email')
        return None
    agent = source.removeprefix('openagents:')
    # Adapters without a reply ID can only be attributed when the routed
    # requests since this agent's previous final answer have one requester.
    # Concurrent requests from different people are ambiguous; do not guess.
    candidates = store.read_messages(scope, Latest(200, Order.NEWEST_BY_TIME))
    requesters = set()
    for parent in candidates:
        if (parent.payload or {}).get('message_type', 'chat') != 'chat':
            continue
        if parent.source == source:
            break
        if agent not in ((parent.metadata_ or {}).get('target_agents') or []):
            continue
        requester = sender_email(parent) or (parent.metadata_ or {}).get('requester_email')
        if not requester:
            return None
        requesters.add(requester)
    return next(iter(requesters)) if len(requesters) == 1 else None


# Clients display "99+" above 99, so a thread's unread count (and the
# "your request was answered" completion time) only looks at its newest
# UNREAD_CAP unread messages instead of up to 30 days of history.
UNREAD_CAP = 100


def thread_activity(db, workspace_id, channels, markers, viewer_email):
    markers = {c.name: markers[c.name] for c in channels if c.name in markers}
    from app.services.event_store import EventStore, Viewer
    from app.services.visibility import Viewer as PrincipalViewer

    return EventStore(db, workspace_id, Viewer(PrincipalViewer(False, viewer_email))).read_room_activity(
        markers, unread_cutoff_ms(), UNREAD_CAP,
    )
