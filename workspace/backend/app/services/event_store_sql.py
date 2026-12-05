"""SQL shapes used by EventStore's bulk read and poll methods."""
from sqlalchemy import and_, case, func, literal_column, or_, select, text, true

from app.models import EventRecord

_PYTHON_WHITESPACE = ''.join(chr(i) for i in range(0x3001) if chr(i).isspace())

POLL_PREFIXES = ('workspace.message.posted', 'workspace.agent.control', 'workspace.tool_result')


def event_type_filter(prefix):
    # Constants let PostgreSQL prove the partial-index predicate even with a
    # generic prepared plan. Preserve the API's existing LIKE-prefix semantics
    # (including the underscore in tool_result); never interpolate user input.
    if prefix in POLL_PREFIXES:
        return EventRecord.type.like(literal_column("'" + prefix + "%'"))
    return EventRecord.type.startswith(prefix)

_TYPES_SKIP_SCAN = text(
    "WITH RECURSIVE t(type) AS ("
    " SELECT min(type) FROM events WHERE network_id = :w"
    " UNION ALL"
    " SELECT (SELECT min(e.type) FROM events e WHERE e.network_id = :w AND e.type > t.type)"
    " FROM t WHERE t.type IS NOT NULL"
    ") SELECT type FROM t WHERE type IS NOT NULL"
)

def latest_channel_query(workspace_id, event_type, visibility_filters=(), *,
                         postgres=False, events=None):
    events = events if events is not None else EventRecord.__table__
    e = events.c
    # Keep this literal predicate identical to the partial index predicate.
    # No user input is interpolated into SQL.
    channel_filter = e.target.like(literal_column("'channel/%'"))
    scope = (e.network_id == workspace_id, channel_filter)
    filters = (*scope, *visibility_filters)
    if event_type:
        filters += (e.type.startswith(event_type),)

    if postgres:
        # A loose index scan jumps to the next target instead of DISTINCT over
        # every historical event. Deriving targets from events also preserves
        # previews for legacy channels missing from the channels projection.
        targets = (select(e.target).where(*scope).order_by(e.target).limit(1)
                   .cte('preview_targets', recursive=True))
        following = (select(e.target).where(*scope, e.target > targets.c.target)
                     .order_by(e.target).limit(1).correlate(targets).lateral())
        targets = targets.union_all(
            select(following.c.target).select_from(targets.join(following, true())))
        latest = (select(e.id).where(*filters, e.target == targets.c.target)
                  .order_by(e.timestamp.desc(), e.id.desc()).limit(1)
                  .correlate(targets).lateral())
        winners = (select(latest.c.id).select_from(targets.join(latest, true()))
                   .cte('preview_winners'))
    else:
        # SQLite has no LATERAL. Rank only narrow IDs, then fetch the payloads
        # of winning rows. Use the same deterministic tie-break as PostgreSQL.
        ranked = select(e.id, func.row_number().over(
            partition_by=e.target,
            order_by=(e.timestamp.desc(), e.id.desc()),
        ).label('rn')).where(*filters).subquery()
        winners = select(ranked.c.id).where(ranked.c.rn == 1).cte('preview_winners')

    return select(events).join(winners, e.id == winners.c.id)


def _columns(events):
    e = events.c
    return (case((e.source <= e.target, e.source), else_=e.target),
            case((e.source > e.target, e.source), else_=e.target))


def _scope(events, workspace_id):
    e = events.c
    return (
        e.network_id == workspace_id,
        # Static literals let PostgreSQL use the partial index even with a
        # generic prepared plan. No caller input is interpolated here.
        e.visibility == literal_column("'direct'"),
        e.type == literal_column("'workspace.message.posted'"),
        func.lower(e.source) != 'human:system',
        func.lower(e.target) != 'human:system',
        ~e.target.startswith('channel/'),
    )


def conversation_pairs_query(workspace_id, limit, agent=None, visibility_filters=(), *, events=None):
    events = events if events is not None else EventRecord.__table__
    e = events.c
    a, b = _columns(events)
    query = select(a.label('agent_a'), b.label('agent_b'),
                   func.max(e.timestamp).label('last_ts'), func.count().label('msg_count')).where(
        *_scope(events, workspace_id), *visibility_filters)
    if agent:
        query = query.where(or_(e.source == agent, e.target == agent))
    # Count the complete history, including legacy pairs without a thread-link
    # row. The partial covering index avoids reading channel messages/payloads.
    return query.group_by(a, b).order_by(func.max(e.timestamp).desc(), a, b).limit(limit)


def conversation_detail_queries(workspace_id, pairs, read_markers, own_addresses, cutoff, *, events=None):
    """At most two queries, independent of the number of returned pairs."""
    if not pairs:
        return None, None
    events = events if events is not None else EventRecord.__table__
    e = events.c
    a, b = _columns(events)
    latest_filters, unread_filters = [], []
    for row in pairs:
        pair = or_(and_(e.source == row.agent_a, e.target == row.agent_b),
                   and_(e.source == row.agent_b, e.target == row.agent_a))
        latest_filters.append(and_(pair, e.timestamp == row.last_ts))
        marker = read_markers.get(f'dm:{row.agent_a},{row.agent_b}')
        if marker is not None:
            unread_filters.append(and_(pair, e.timestamp > marker))

    # Rank narrow IDs only, then fetch the winning payload. Timestamp ties
    # have a stable ID tie-break and cannot duplicate a conversation.
    ranked = select(e.id, a.label('agent_a'), b.label('agent_b'),
                    func.row_number().over(partition_by=(a, b), order_by=e.id.desc()).label('rn')).where(
        *_scope(events, workspace_id), or_(*latest_filters)).subquery()
    latest = select(ranked.c.agent_a, ranked.c.agent_b, e.source, e.payload, e.timestamp).join(
        ranked, e.id == ranked.c.id).where(ranked.c.rn == 1)
    unread = None
    if unread_filters:
        unread = select(a.label('agent_a'), b.label('agent_b'), func.count().label('unread_count')).where(
            *_scope(events, workspace_id), or_(*unread_filters), e.timestamp >= cutoff,
            e.target.in_(own_addresses), ~e.source.in_(own_addresses),
            or_(e.payload['message_type'].as_string().is_(None),
                e.payload['message_type'].as_string().notin_(['thinking', 'status', 'todos'])),
        ).group_by(a, b)
    return latest, unread


def _json_truthy(expression):
    # Match Python truthiness for all JSON types, including legacy non-string
    # content. JSONB numeric equality also handles 0.0 and other zero spellings.
    return f"COALESCE({expression} NOT IN ('null'::jsonb, 'false'::jsonb, '0'::jsonb, '\"\"'::jsonb, '[]'::jsonb, '{{}}'::jsonb), false)"


def _unread_summary_query(workspace_id, markers, viewer_email, cutoff, cap=100):
    """Indexed per-channel aggregates; keep each channel's exact read marker.

    LATERAL bounds each scan by workspace/target/type/timestamp, matching the
    existing events index. Only messages in the last 30 days and after the
    person's read marker count; the response echoes the original marker so
    clients can reject stale results without treating the cutoff as a read.
    """
    params = {'workspace_id': str(workspace_id), 'viewer_email': viewer_email, 'cutoff': cutoff,
              'unread_cap': cap,
              # Match str.strip(), including Unicode whitespace, in SQL btrim.
              'strip_chars': _PYTHON_WHITESPACE}
    values = []
    for i, (name, at) in enumerate(markers.items()):
        values.append(f'(CAST(:target_{i} AS text), CAST(:read_{i} AS bigint))')
        params[f'target_{i}'] = f'channel/{name}'
        params[f'read_{i}'] = at

    def normalized(expr):
        return f'lower(btrim({expr}, :strip_chars))'

    candidates = []
    for field in ("e.payload->'sender_email'", "e.metadata->'sender_email'", "e.payload->'sender_id'"):
        value = normalized(f"({field}) #>> '{{}}'")
        # human_sender_email accepts one @, nonempty parts, and no whitespace.
        candidates.append(f"CASE WHEN jsonb_typeof({field}) = 'string' "
                          f"AND {value} ~ '^[^@]+@[^@]+$' "
                          f"AND translate({value}, :strip_chars, '') = {value} THEN {value} END")
    source_identity = normalized('substring(e.source FROM 7)')
    sender = (f"CASE WHEN left(e.source, 6) = 'human:' THEN CASE "
              f"WHEN strpos({source_identity}, '@') > 0 THEN {source_identity} "
              f"ELSE COALESCE({', '.join(candidates)}) END END")
    message_type = "e.payload->'message_type'"
    query = f"""
        SELECT marker.target, summary.unread_count, summary.completion_at
        FROM (VALUES {', '.join(values)}) AS marker(target, read_at)
        CROSS JOIN LATERAL (
            SELECT count(*) AS unread_count,
                   max(CASE WHEN :viewer_email != ''
                            AND left(recent.source, 11) = 'openagents:'
                            AND recent.requester_email = :viewer_email
                       THEN recent.timestamp END) AS completion_at
            FROM (
                -- Newest first, at most UNREAD_CAP rows: clients show "99+"
                -- beyond 99, so counting further only re-read thread history.
                SELECT e.timestamp, e.source, e.metadata->>'requester_email' AS requester_email
                FROM events e
                WHERE e.network_id = CAST(:workspace_id AS uuid)
                  AND e.target = marker.target
                  AND e.type = 'workspace.message.posted'
                  AND e.timestamp > marker.read_at
                  AND e.timestamp >= :cutoff
                  AND e.visibility != 'direct'
                  AND (NOT {_json_truthy(message_type)} OR {message_type} = '"chat"'::jsonb)
                  AND {_json_truthy("e.payload->'content'")}
                  AND (:viewer_email = '' OR ({sender}) IS DISTINCT FROM :viewer_email)
                ORDER BY e.timestamp DESC
                LIMIT :unread_cap
            ) AS recent
        ) AS summary
    """
    return query, params
