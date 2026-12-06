"""Read events using the caller's session and existing read authority."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Optional

from sqlalchemy import Text, and_, case, cast, func, literal_column, or_, select, text, true
from sqlalchemy.orm import Session

from app.models import MESSAGE_CHAT_SQL, MESSAGE_TEXT_SQL, EventRecord
from app.services.access_model import Principal
from app.services import virtual_rooms

POSTED = "workspace.message.posted"


@dataclass(frozen=True)
class Viewer:
    principal: Principal


@dataclass(frozen=True)
class Agent:
    principal: Principal


@dataclass(frozen=True)
class Service:
    """An internal caller that has already checked access to its inputs."""


Authority = Viewer | Agent | Service


@dataclass(frozen=True)
class Channel:
    name: str

    @property
    def target(self) -> str:
        return f"channel/{self.name}"


@dataclass(frozen=True)
class DirectPair:
    a: str
    b: str


@dataclass(frozen=True)
class VirtualRoom:
    name: str


Room = Channel | DirectPair | VirtualRoom


@dataclass(frozen=True)
class Channels:
    names: tuple[str, ...]


@dataclass(frozen=True)
class WorkspaceEvents:
    pass


@dataclass(frozen=True)
class ExactTarget:
    address: str


@dataclass(frozen=True)
class AddressPair:
    """The legacy pair match used by browser presence and shared media."""
    a: str
    b: str


Scope = Room | Channels | WorkspaceEvents | ExactTarget | AddressPair


class Order(Enum):
    NEWEST = auto()
    OLDEST = auto()
    NEWEST_BY_TIME = auto()
    OLDEST_BY_TIME = auto()
    UNSORTED = auto()


@dataclass(frozen=True)
class Cursor:
    timestamp: int
    id: str


@dataclass(frozen=True)
class Latest:
    limit: int
    order: Order = Order.NEWEST
    offset: int | None = None


@dataclass(frozen=True)
class First:
    limit: int
    order: Order = Order.OLDEST


@dataclass(frozen=True)
class Before:
    cursor: Cursor
    limit: int


@dataclass(frozen=True)
class After:
    cursor: Cursor
    limit: int


@dataclass(frozen=True)
class BeforeTime:
    timestamp: int
    limit: int
    offset: int | None = None


@dataclass(frozen=True)
class Since:
    timestamp: int
    limit: int | None = None
    order: Order = Order.NEWEST
    inclusive: bool = True


@dataclass(frozen=True)
class BetweenTimes:
    after: int
    before: int
    limit: int | None = None
    order: Order = Order.NEWEST
    include_after: bool = False


@dataclass(frozen=True)
class Around:
    anchor: Cursor
    before: int
    after: int


@dataclass(frozen=True)
class Whole:
    order: Order = Order.UNSORTED


MessageWindow = Latest | First | Before | After | BeforeTime | Since | BetweenTimes | Around | Whole


class RowConsistency(Enum):
    SNAPSHOT = auto()
    REFRESH = auto()
    FOR_UPDATE = auto()
    FOR_UPDATE_REFRESH = auto()


class Visibility(Enum):
    ANY = auto()
    CHANNEL_HISTORY = auto()  # Legacy visibility != 'direct' (NULL is excluded).
    DIRECT = auto()


@dataclass(frozen=True)
class StartsWith:
    prefix: str


@dataclass(frozen=True)
class Like:
    pattern: str


@dataclass(frozen=True)
class ReplyTo:
    message_id: str


@dataclass(frozen=True)
class Cites:
    message_id: str


@dataclass(frozen=True)
class WakeReply:
    target: str
    event_id: str | None


@dataclass(frozen=True)
class RoutineFire:
    routine_id: str


@dataclass(frozen=True)
class UnsharedIssueReply:
    issue_id: str


Relation = ReplyTo | Cites | WakeReply | RoutineFire | UnsharedIssueReply


class ChatKind(Enum):
    ANY = auto()
    EXACT = auto()
    INCLUDING_MISSING = auto()
    INCLUDING_MISSING_PG_TEXT = auto()


class ArtifactCandidate(Enum):
    MEDIA = auto()
    PICTURE = auto()
    WEB = auto()


@dataclass(frozen=True)
class EventMatch:
    type: str | None = None
    source: str | StartsWith | Like | tuple[Like, ...] | None = None
    visibility: Visibility = Visibility.ANY
    chat: ChatKind = ChatKind.ANY
    relation: Relation | None = None
    exclude_id: str | None = None
    unrecalled: bool = False
    exclude_routing: bool = False
    nonblank: bool = False
    artifact: ArtifactCandidate | None = None
    text_words: tuple[str, ...] = ()


@dataclass(frozen=True)
class MessageIds:
    ids: tuple[str, ...]
    scope: Scope = WorkspaceEvents()
    where: EventMatch = EventMatch()


@dataclass(frozen=True)
class RawEventIds:
    ids: tuple[str, ...]
    scope: Scope = WorkspaceEvents()


@dataclass(frozen=True)
class EventTargetIds:
    ids: tuple[str, ...]
    scope: Scope


@dataclass(frozen=True)
class GuestAnchor:
    """An anchor in this workspace, checked against the target by its caller."""
    id: str


@dataclass(frozen=True)
class ReceiptId:
    """Physical PK lookup for an authorized receipt or signed trigger."""
    id: str


IdLookup = MessageIds | RawEventIds | EventTargetIds | GuestAnchor | ReceiptId


class Projection(Enum):
    ENVELOPE = auto()
    ID = auto()
    TIMESTAMP = auto()
    PAYLOAD = auto()
    METADATA = auto()
    TIMESTAMP_AND_PAYLOAD = auto()
    TARGET_AND_METADATA = auto()
    EXISTS = auto()


def _columns(projection: Projection):
    e = EventRecord
    return {
        Projection.ENVELOPE: (e,),
        Projection.ID: (e.id,),
        Projection.TIMESTAMP: (e.timestamp,),
        Projection.PAYLOAD: (e.payload,),
        Projection.METADATA: (e.metadata_,),
        Projection.TIMESTAMP_AND_PAYLOAD: (e.timestamp, e.payload),
        Projection.TARGET_AND_METADATA: (e.target, e.metadata_),
    }[projection]


def _room_conditions(scope: Scope):
    e = EventRecord
    match scope:
        case Channel():
            return (e.target == scope.target,)
        case ExactTarget(address):
            return (e.target == address,)
        case Channels(names):
            return (e.target.in_([f"channel/{name}" for name in names]),)
        case DirectPair(a, b) | AddressPair(a, b):
            pair = or_(and_(e.source == a, e.target == b), and_(e.source == b, e.target == a))
            return (e.visibility == "direct", pair) if isinstance(scope, DirectPair) else (pair,)
        case WorkspaceEvents():
            return ()
    raise TypeError(f"Unknown event scope: {scope!r}")


def _relation_condition(relation: Relation):
    e = EventRecord
    match relation:
        case ReplyTo(message_id):
            return e.metadata_["in_reply_to"].astext == message_id
        case Cites(message_id):
            return e.metadata_["reply_to"]["message_id"].astext == message_id
        case WakeReply(target, event_id):
            reference = e.metadata_["in_reply_to"].as_string()
            reply = and_(e.target == target, reference.is_(None))
            return or_(reply, reference == str(event_id)) if event_id else reply
        case RoutineFire(routine_id):
            return e.payload["routine_id"].astext == routine_id
        case UnsharedIssueReply(issue_id):
            from app.models import IssueComment

            shared = select(IssueComment.source_event_id).where(
                IssueComment.issue_id == issue_id, IssueComment.source_event_id.is_not(None),
            )
            return e.id.not_in(shared)
    raise TypeError(f"Unknown event relation: {relation!r}")


def _conditions(match: EventMatch):
    e = EventRecord
    if match.type is not None:
        yield e.type == match.type
    source = match.source
    if isinstance(source, str):
        yield e.source == source
    elif isinstance(source, StartsWith):
        yield e.source.startswith(source.prefix)
    elif isinstance(source, Like):
        yield e.source.like(source.pattern)
    elif isinstance(source, tuple):
        yield or_(*(e.source.like(value.pattern) for value in source))
    if match.visibility is Visibility.CHANNEL_HISTORY:
        yield e.visibility != "direct"
    elif match.visibility is Visibility.DIRECT:
        yield e.visibility == "direct"
    if match.chat is ChatKind.EXACT:
        yield e.payload["message_type"].astext == "chat"
    elif match.chat is ChatKind.INCLUDING_MISSING:
        yield func.coalesce(e.payload["message_type"].as_string(), "chat") == "chat"
    elif match.chat is ChatKind.INCLUDING_MISSING_PG_TEXT:
        yield func.coalesce(e.payload["message_type"].astext, "chat") == "chat"
    if match.relation is not None:
        yield _relation_condition(match.relation)
    if match.exclude_id is not None:
        yield e.id != match.exclude_id
    if match.unrecalled:
        yield func.coalesce(e.metadata_["recalled"].as_boolean(), False).is_(False)
    if match.exclude_routing:
        yield e.metadata_["routing_assignment"].as_string().is_(None)
    if match.nonblank:
        yield func.trim(e.payload["content"].as_string()) != ""
    if match.text_words:
        # Match the partial expression index, with literal substring patterns.
        yield literal_column(MESSAGE_CHAT_SQL)
        content = literal_column(MESSAGE_TEXT_SQL, Text())
        for word in match.text_words:
            yield content.ilike(substring_pattern(word), escape="/")
    if match.artifact is not None:
        payload = cast(e.payload, Text)
        if match.artifact is ArtifactCandidate.MEDIA:
            yield or_(payload.like("%attachments%"), payload.like("%/files/%"))
        else:
            yield payload.like("%image/%" if match.artifact is ArtifactCandidate.PICTURE else "%http%")


def substring_pattern(value: str) -> str:
    return "%" + value.replace("/", "//").replace("%", "/%").replace("_", "/_") + "%"


def _window(statement, window: MessageWindow):
    e = EventRecord
    match window:
        case Latest(limit, order, offset):
            if offset is not None:
                statement = statement.offset(offset)
        case First(limit, order):
            pass
        case Before(cursor, limit):
            order = Order.NEWEST
            statement = statement.where(or_(
                e.timestamp < cursor.timestamp, and_(e.timestamp == cursor.timestamp, e.id < cursor.id),
            ))
        case After(cursor, limit):
            order = Order.OLDEST
            statement = statement.where(or_(
                e.timestamp > cursor.timestamp, and_(e.timestamp == cursor.timestamp, e.id > cursor.id),
            ))
        case BeforeTime(timestamp, limit, offset):
            order = Order.NEWEST
            statement = statement.where(e.timestamp < timestamp)
            if offset is not None:
                statement = statement.offset(offset)
        case Since(timestamp, limit, order, inclusive):
            statement = statement.where(e.timestamp >= timestamp if inclusive else e.timestamp > timestamp)
        case BetweenTimes(after, before, limit, order, include_after):
            statement = statement.where(e.timestamp >= after if include_after else e.timestamp > after, e.timestamp < before)
        case Whole(order):
            limit = None
        case _:
            raise TypeError(f"Unknown event window: {window!r}")
    if order is Order.NEWEST:
        statement = statement.order_by(e.timestamp.desc(), e.id.desc())
    elif order is Order.OLDEST:
        statement = statement.order_by(e.timestamp, e.id)
    elif order is Order.NEWEST_BY_TIME:
        statement = statement.order_by(e.timestamp.desc())
    elif order is Order.OLDEST_BY_TIME:
        statement = statement.order_by(e.timestamp)
    return statement.limit(limit) if limit is not None else statement



@dataclass(frozen=True)
class StreamScope:
    channel: str | None = None
    target: str | None = None


@dataclass(frozen=True)
class PollScope:
    target: str | None
    channel: str | None
    conversation: str | None
    member: str | None


@dataclass(frozen=True)
class PollWindow:
    after: str | None
    before: str | None
    sort: str
    limit: int


@dataclass(frozen=True)
class PollMatch:
    event_type: str | None
    search: str | None
    exclude_message_types: str | None
    agent: str | None
    hidden_targets: set[str]
    dm_addresses: list[str] | None


@dataclass(frozen=True)
class PollResult:
    rows: list[EventRecord]
    after_position: dict | None
    head_snapshot: dict | None
    empty_membership: bool = False
    invalid_conversation: bool = False
    scanned_cursor: str | None = None
    scanned_more: bool | None = None


@dataclass(frozen=True)
class DiscoveredChannels:
    """All channel targets present in events, including legacy targets."""


@dataclass(frozen=True)
class LatestEvent:
    type_prefix: str | None


@dataclass(frozen=True)
class LatestMessage:
    where: EventMatch


@dataclass(frozen=True)
class AllConversationPairs:
    backfill: bool = False


@dataclass(frozen=True)
class PairsThrough:
    watermark: int


@dataclass(frozen=True)
class PairsAfter:
    watermark: int


@dataclass(frozen=True)
class ConversationDetails:
    pairs: list
    read_markers: dict
    own_addresses: list[str]
    cutoff: int


ConversationRequest = AllConversationPairs | PairsThrough | PairsAfter | ConversationDetails


def _is_person_address(col):
    """SQL: the address is a person identified by email (`human:<email>`)."""
    return and_(col.startswith("human:"), col.like("%@%"))


def _dm_addresses(viewer) -> Optional[list]:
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


def _dm_privacy_clause(viewer_email):
    """Rows a person may read, as far as direct messages are concerned.

    Non-direct events are untouched. A direct event is readable when the
    viewer is one of its two sides, or when neither side is a person with an
    email — agent↔agent DMs, and legacy `human:user` DMs which cannot be
    attributed to anyone (kept so existing history does not disappear).
    """
    # Accepts a person's email (legacy call shape) or a list of addresses
    # from _dm_addresses().
    if isinstance(viewer_email, (list, tuple)):
        mine = [a for a in viewer_email if a]
    else:
        mine = [f"human:{viewer_email}"] if viewer_email else []
    allowed = [
        EventRecord.visibility.is_(None),
        EventRecord.visibility != "direct",
        and_(~_is_person_address(EventRecord.source), ~_is_person_address(EventRecord.target)),
    ]
    if mine:
        allowed += [EventRecord.source.in_(mine), EventRecord.target.in_(mine)]
    return or_(*allowed)


_PYTHON_WHITESPACE = ''.join(chr(i) for i in range(0x3001) if chr(i).isspace())

POLL_PREFIXES = ('workspace.message.posted', 'workspace.agent.control', 'workspace.tool_result')


def _event_type_filter(prefix):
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

def _like_prefix_regex(prefix):
    # SQL LIKE semantics for `prefix%`: '_' matches one character, '%' any run.
    out = []
    for ch in prefix:
        out.append('.' if ch == '_' else '.*' if ch == '%' else re.escape(ch))
    return re.compile(''.join(out), re.S)


def _workspace_types_matching(db, workspace_id, prefix):
    """Event types present in the workspace that `type LIKE prefix%` matches.

    A recursive skip scan over (network_id, type) costs one index probe per
    distinct type (about 20) instead of reading the workspace's events. Polls
    then filter with type IN (...) and can range-scan (network_id, type,
    timestamp); a LIKE with a bound parameter cannot, so a poll for a rare
    type used to read every heartbeat event in the workspace.
    """
    if db.bind.dialect.name == "postgresql":
        rows = db.execute(_TYPES_SKIP_SCAN, {"w": str(workspace_id)}).scalars().all()
    else:
        rows = db.execute(select(EventRecord.type).where(
            EventRecord.network_id == workspace_id).distinct()).scalars().all()
    pattern = _like_prefix_regex(prefix)
    return sorted(t for t in rows if pattern.match(t))


def _latest_channel_query(workspace_id, event_type, visibility_filters=(), *,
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


def _pair_columns(events):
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


def _conversation_pairs_query(workspace_id, limit, agent=None, visibility_filters=(), *, events=None):
    events = events if events is not None else EventRecord.__table__
    e = events.c
    a, b = _pair_columns(events)
    query = select(a.label('agent_a'), b.label('agent_b'),
                   func.max(e.timestamp).label('last_ts'), func.count().label('msg_count')).where(
        *_scope(events, workspace_id), *visibility_filters)
    if agent:
        query = query.where(or_(e.source == agent, e.target == agent))
    # Count the complete history, including legacy pairs without a thread-link
    # row. The partial covering index avoids reading channel messages/payloads.
    return query.group_by(a, b).order_by(func.max(e.timestamp).desc(), a, b).limit(limit)


def _conversation_detail_queries(workspace_id, pairs, read_markers, own_addresses, cutoff, *, events=None):
    """At most two queries, independent of the number of returned pairs."""
    if not pairs:
        return None, None
    events = events if events is not None else EventRecord.__table__
    e = events.c
    a, b = _pair_columns(events)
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

@dataclass(frozen=True)
class EventStore:
    db: Session
    workspace_id: str
    authority: Authority

    def virtual_source(self, name: str, bot: str, *, lock: bool = False):
        """Resolve an assigned room and optionally lock its source before making changes."""
        room = virtual_rooms.find(self.workspace_id, name)
        if room is None or room.bot != bot:
            return None, None
        consistency = RowConsistency.FOR_UPDATE_REFRESH if lock else RowConsistency.SNAPSHOT
        anchor = self.get_events(MessageIds((room.anchor,), Channel(room.source)), consistency).get(room.anchor)
        if lock and anchor is not None:
            room = virtual_rooms.find(self.workspace_id, name)
        entry = ((anchor.metadata_ or {}).get(virtual_rooms.ASSISTANTS) or {}).get(bot) if anchor else None
        if not room or not entry:
            return None, None
        return room, anchor

    def _read_virtual_note(self, room):
        return self.db.scalar(select(EventRecord).where(
            EventRecord.network_id == self.workspace_id, EventRecord.id == room.note,
            EventRecord.target == room.target, EventRecord.type == POSTED,
        ))

    def virtual_receipt(self, target: str, bot: str, event_id: str):
        notes = self.db.scalars(select(EventRecord.metadata_).where(
            EventRecord.network_id == self.workspace_id, EventRecord.target == target, EventRecord.type == POSTED,
        )).all()
        return next((receipt for metadata in notes if (metadata or {}).get("target_agents") == [bot]
                     and (receipt := (metadata.get("virtual_receipts") or {}).get(event_id))), None)

    def save_virtual_receipt(self, room, event_id: str, fingerprint: str):
        note = self._read_virtual_note(room)
        if note is None:
            return
        meta = dict(note.metadata_ or {})
        meta["virtual_receipts"] = {**(meta.get("virtual_receipts") or {}), event_id: fingerprint}
        note.metadata_ = meta

    def confirm_virtual_read(self, name: str, bot: str, note_id: str, *, completed: bool = False,
                             after_commit=None) -> bool:
        from fastapi import HTTPException

        try:
            room, anchor = self.virtual_source(name, bot, lock=True)
            if room is None or room.note != note_id:
                if after_commit is None:
                    self.db.rollback()
                return False
            if room.confirm_on_completion and not completed:
                if after_commit is None:
                    self.db.rollback()
                return True
            if virtual_rooms.touch(self.workspace_id, room, read=True) is None:
                if after_commit is None:
                    self.db.rollback()
                return False
        except HTTPException:
            if after_commit is None:
                self.db.rollback()
            raise

        reads = dict((anchor.metadata_ or {}).get(virtual_rooms.ASSISTANTS) or {})
        first_read = not reads[room.bot].get("delivered")
        if first_read:
            reads[room.bot] = {"display_name": reads[room.bot]["display_name"], "delivered": True}
            anchor.metadata_ = {**(anchor.metadata_ or {}), virtual_rooms.ASSISTANTS: reads}
        if after_commit is None:
            self.db.commit()
            if first_read:
                virtual_rooms.publish_source(anchor)
        elif first_read:
            event = virtual_rooms.snapshot(anchor)
            after_commit(lambda: virtual_rooms.publish_snapshot(self.workspace_id, event))
        return True

    def read_virtual_history(self, scope: VirtualRoom, before: int = virtual_rooms.CONTEXT_BEFORE,
                             after: int = virtual_rooms.CONTEXT_AFTER):
        principal = self.authority.principal if isinstance(self.authority, Agent) else None
        if not principal or not principal.agent_name:
            return None
        room, anchor = self.virtual_source(scope.name, principal.agent_name)
        if room is None:
            return None
        from app.models import Channel as ChannelRecord, ChannelMember

        member = self.db.scalar(select(ChannelMember.agent_name).join(
            ChannelRecord, ChannelMember.channel_id == ChannelRecord.id,
        ).where(ChannelRecord.workspace_id == self.workspace_id, ChannelRecord.name == room.source,
                ChannelRecord.status != "deleted", ChannelMember.agent_name == room.bot))
        if not member:
            return None
        note = self._read_virtual_note(room)
        if note is None:
            return None
        context = self.read_messages(
            Channel(room.source), Around(Cursor(anchor.timestamp, anchor.id), before, after),
            EventMatch(chat=ChatKind.INCLUDING_MISSING, unrecalled=True, exclude_routing=True),
        )
        rows = [EventRecord(id=row.id, network_id=self.workspace_id, type=row.type, source=row.source,
                            target=room.target, payload=row.payload, metadata_=row.metadata_,
                            timestamp=row.timestamp, visibility="channel") for row in context]
        rows.append(note)
        rows.extend(EventRecord(network_id=self.workspace_id, target=room.target, **post["event"])
                    for post in room.posts)
        return rows, note

    def read_messages(self, scope: Scope, window: MessageWindow, where: EventMatch = EventMatch()) -> list[EventRecord]:
        if isinstance(scope, VirtualRoom):
            history = self.read_virtual_history(scope)
            return history[0] if history else []
        posted = replace(where, type=POSTED)
        if isinstance(window, Around):
            anchor = self.get_events(MessageIds((window.anchor.id,), scope, posted)).get(window.anchor.id)
            if anchor is None:
                return []
            cursor = Cursor(anchor.timestamp, anchor.id)
            older = self.read_events(scope, Before(cursor, window.before), posted)
            newer = self.read_events(scope, After(cursor, window.after), posted)
            return [*reversed(older), anchor, *newer]
        return self.read_events(scope, window, posted)

    def get_events(self, lookup: IdLookup, consistency: RowConsistency = RowConsistency.SNAPSHOT):
        e = EventRecord
        if isinstance(lookup, GuestAnchor):
            row = self.db.scalar(select(e).where(e.network_id == self.workspace_id, e.id == lookup.id))
            return {row.id: row} if row is not None and self._visible_row(row) else {}
        if isinstance(lookup, ReceiptId):
            row = self.db.get(e, lookup.id)
            if row is None or str(row.network_id) != str(self.workspace_id):
                return {}
            return {row.id: row} if self._visible_row(row) else {}
        if not lookup.ids:
            return {}
        conditions = (e.network_id == self.workspace_id, *_room_conditions(lookup.scope))
        if isinstance(lookup, EventTargetIds):
            query = select(e.id, e.target).where(*conditions, e.id.in_(lookup.ids), *self._visibility_conditions())
            return dict(self.db.execute(query).all())
        query = select(e).where(*conditions)
        if isinstance(lookup, MessageIds):
            query = query.where(*_conditions(replace(lookup.where, type=POSTED)))
        id_condition = e.id == lookup.ids[0] if len(lookup.ids) == 1 else e.id.in_(lookup.ids)
        query = query.where(id_condition)
        if consistency in (RowConsistency.FOR_UPDATE, RowConsistency.FOR_UPDATE_REFRESH):
            query = query.with_for_update()
        if consistency in (RowConsistency.REFRESH, RowConsistency.FOR_UPDATE_REFRESH):
            query = query.execution_options(populate_existing=True)
        return {row.id: row for row in self.db.scalars(query) if self._visible_row(row)}

    def read_events(
        self,
        scope: Scope | PollScope,
        window: MessageWindow | PollWindow,
        match: EventMatch | PollMatch = EventMatch(),
        projection: Projection = Projection.ENVELOPE,
        *,
        consistency: RowConsistency = RowConsistency.SNAPSHOT,
    ):
        if isinstance(scope, PollScope) and isinstance(window, PollWindow) and isinstance(match, PollMatch):
            return self._poll(scope, window, match)
        conditions = (
            EventRecord.network_id == self.workspace_id, *_room_conditions(scope), *_conditions(match),
            *self._visibility_conditions(),
        )
        if projection is Projection.EXISTS:
            from sqlalchemy import exists

            if isinstance(window, Whole):
                query = exists().where(*conditions)
            else:
                query = _window(select(EventRecord.id).where(*conditions), window).order_by(None).exists()
            return bool(self.db.scalar(select(query)))
        columns = _columns(projection)
        query = _window(select(*columns).where(*conditions), window)
        if consistency is RowConsistency.REFRESH:
            query = query.execution_options(populate_existing=True)
        rows = self.db.execute(query)
        return rows.scalars().all() if len(columns) == 1 else rows.all()

    def latest_timestamp(self, scope: Scope, match: EventMatch) -> int | None:
        return self.db.scalar(select(func.max(EventRecord.timestamp)).where(
            EventRecord.network_id == self.workspace_id,
            *_room_conditions(scope),
            *_conditions(match),
            *self._visibility_conditions(),
        ))

    def count_events_by_room(self, rooms: Channels, types: str | None = None):
        e = EventRecord
        query = select(e.target, func.count()).where(e.network_id == self.workspace_id)
        if types is not None:
            query = query.where(e.type == types)
        query = query.where(*_room_conditions(rooms), *self._visibility_conditions()).group_by(e.target)
        return dict(self.db.execute(query).all())

    def summarize_messages_by_room(self, rooms: Channels, cutoff: int, where: EventMatch):
        e = EventRecord
        query = select(e.target, func.count(), func.max(e.timestamp)).where(
            e.network_id == self.workspace_id, e.type == POSTED, e.timestamp >= cutoff,
            *_room_conditions(rooms), *_conditions(where), *self._visibility_conditions(),
        ).group_by(e.target).order_by(func.max(e.timestamp).desc(), e.target)
        return self.db.execute(query).all()

    def read_latest_by_room(self, rooms: DiscoveredChannels | Channels, pick: LatestEvent | LatestMessage):

        e = EventRecord
        if isinstance(rooms, DiscoveredChannels) and isinstance(pick, LatestEvent):
            filters = self._visibility_conditions()
            query = _latest_channel_query(self.workspace_id, pick.type_prefix, filters,
                                         postgres=self.db.get_bind().dialect.name == "postgresql")
            return self.db.execute(query).all()
        if isinstance(rooms, Channels) and isinstance(pick, LatestMessage):
            ranked = select(
                e.id, e.target,
                func.row_number().over(partition_by=e.target, order_by=(e.timestamp.desc(), e.id.desc())).label("rank"),
            ).where(
                e.network_id == self.workspace_id, *_room_conditions(rooms),
                e.type == POSTED, *_conditions(pick.where), *self._visibility_conditions(),
            ).subquery()
            return self.db.scalars(select(e).join(ranked, ranked.c.id == e.id).where(ranked.c.rank == 1)).all()
        raise TypeError("Channel discovery requires a raw event type prefix")

    def read_room_activity(self, markers: dict[str, int], cutoff: int, cap: int):
        from app.services.thread_activity import sender_email

        result = {name: {"read_at": at, "unread_count": 0, "completion_at": None} for name, at in markers.items()}
        if not markers:
            return result
        viewer_email = (self.authority.principal.email or "").lower() if isinstance(self.authority, Viewer) else ""
        if self.db.get_bind().dialect.name == "postgresql":
            query, params = _unread_summary_query(self.workspace_id, markers, viewer_email, cutoff, cap)
            for target, count, completion in self.db.execute(text(query), params):
                result[target.removeprefix("channel/")].update(unread_count=count, completion_at=completion)
            return result

        e = EventRecord
        events = self.db.execute(select(e).where(
            e.network_id == self.workspace_id,
            e.type == POSTED,
            e.visibility != "direct",
            e.timestamp >= cutoff,
            or_(*(and_(e.target == f"channel/{name}", e.timestamp > at) for name, at in markers.items())),
        ).order_by(e.timestamp.desc())).scalars()
        for event in events:
            payload = event.payload or {}
            if (payload.get("message_type") or "chat") != "chat" or not payload.get("content"):
                continue
            if viewer_email and sender_email(event) == viewer_email:
                continue
            entry = result[event.target.removeprefix("channel/")]
            if entry["unread_count"] >= cap:
                continue
            entry["unread_count"] += 1
            if event.source.startswith("openagents:") and viewer_email and (event.metadata_ or {}).get("requester_email") == viewer_email:
                entry["completion_at"] = max(entry["completion_at"] or 0, event.timestamp)
        return result

    def list_conversations(self, request: ConversationRequest):

        if isinstance(request, ConversationDetails):
            latest, unread = _conversation_detail_queries(
                self.workspace_id, request.pairs, request.read_markers, request.own_addresses, request.cutoff,
            )
            return (
                {(row.agent_a, row.agent_b): row for row in self.db.execute(latest)} if latest is not None else {},
                {(row.agent_a, row.agent_b): row.unread_count for row in self.db.execute(unread)} if unread is not None else {},
            )
        filters = []
        if isinstance(request, PairsThrough):
            filters.append(EventRecord.timestamp <= request.watermark)
        elif isinstance(request, PairsAfter):
            filters.append(EventRecord.timestamp > request.watermark)
        from app.services.dm_summary import ALL_PAIRS

        limit = 1_000_000_000 if isinstance(request, AllConversationPairs) and request.backfill else ALL_PAIRS
        return self.db.execute(_conversation_pairs_query(self.workspace_id, limit, None, filters))

    def _visible_row(self, row):
        from app.services.visibility import can_view_channel_name

        if virtual_rooms.is_virtual_target(row.target):
            return False
        if isinstance(self.authority, Service):
            return True
        principal = self.authority.principal
        if row.target.startswith("channel/"):
            return can_view_channel_name(self.db, self.workspace_id, principal, row.target[8:])
        if row.visibility != "direct":
            return True
        allowed = _dm_addresses(principal)
        if allowed is None or any(address in allowed for address in (row.source, row.target)):
            return True
        return not any(address.startswith("human:") and "@" in address for address in (row.source, row.target))

    def _visibility_conditions(self):
        from app.services.visibility import hidden_channel_targets

        public_targets = (~EventRecord.target.startswith(virtual_rooms.TARGET_PREFIX),)
        if isinstance(self.authority, Service):
            return public_targets
        principal = self.authority.principal
        hidden = hidden_channel_targets(self.db, self.workspace_id, principal) if principal.is_human else set()
        addresses = _dm_addresses(principal)
        conditions = (*public_targets, EventRecord.target.notin_(list(hidden))) if hidden else public_targets
        return (*conditions, _dm_privacy_clause(addresses)) if addresses is not None else conditions

    def fetch_inbox(
        self, agent: str, after: str | None, limit: int, types: str | None, *,
        scope: PollScope, before: str | None, sort: str, search: str | None,
        exclude_message_types: str | None, hidden_targets: set[str],
        dm_addresses: list[str] | None, head, after_commit,
    ) -> PollResult:
        window = PollWindow(after, before, sort, limit)
        match = PollMatch(types, search, exclude_message_types, agent, hidden_targets, dm_addresses)
        principal = self.authority.principal if not isinstance(self.authority, Service) else None
        with_virtual = bool(principal and principal.agent_name == agent and principal.kind != "human"
                            and not any((scope.target, scope.channel, scope.conversation, scope.member, search)))
        page = self._poll(scope, window, match, head, with_virtual=with_virtual)
        if not with_virtual or not any(virtual_rooms.is_virtual_target(row.target) for row in page.rows):
            return page
        rows = []
        scanned = page.rows[:limit]
        note_names = [row.target.removeprefix("channel/") for row in scanned
                      if virtual_rooms.is_virtual_target(row.target)]
        if len(note_names) > 1:
            # Ascending and descending polls can overlap. Acquire their source
            # locks in the same order, then confirm and return in page order.
            anchors = {room.anchor for name in note_names
                       if (room := virtual_rooms.find(self.workspace_id, name)) and room.bot == agent}
            if len(anchors) > 1:
                self.db.scalars(select(EventRecord.id).where(
                    EventRecord.network_id == self.workspace_id, EventRecord.id.in_(anchors),
                ).order_by(EventRecord.id).with_for_update()).all()
        for row in scanned:
            if not virtual_rooms.is_virtual_target(row.target):
                rows.append(row)
                continue
            # A Redis outage must fail this page so the connector retries from
            # the same cursor instead of skipping a note that is still live.
            if self.confirm_virtual_read(row.target.removeprefix("channel/"), agent, row.id,
                                         after_commit=after_commit):
                rows.append(row)
        return replace(page, rows=rows, scanned_cursor=scanned[-1].id, scanned_more=len(page.rows) > limit)

    def _poll(self, scope: PollScope, window: PollWindow, match: PollMatch, head=None, *, with_virtual=False):
        from sqlalchemy import union_all
        from sqlalchemy.orm import aliased
        from app.models import Channel as ChannelRecord, ChannelMember

        db, workspace_id = self.db, self.workspace_id
        target, channel, conversation, member = scope.target, scope.channel, scope.conversation, scope.member
        after, before, sort, limit = window.after, window.before, window.sort, window.limit
        type, search, exclude_message_types, target_agents = (
            match.event_type, match.search, match.exclude_message_types, match.agent,
        )
        hidden_targets, dm_addresses = match.hidden_targets, match.dm_addresses
        if virtual_rooms.is_virtual_target(target) or (channel and channel.startswith(virtual_rooms.PREFIX)):
            return PollResult([], None, None)
        query = select(EventRecord).where(EventRecord.network_id == workspace_id)
        # Exact targets and direct conversations already exclude the private
        # notes. Keep the per-type scans for an ordinary room on exact equality.
        if not with_virtual and not (channel or target or conversation):
            query = query.where(~EventRecord.target.startswith(virtual_rooms.TARGET_PREFIX))
        if hidden_targets:
            query = query.where(EventRecord.target.notin_(list(hidden_targets)))
        if dm_addresses is not None:
            query = query.where(_dm_privacy_clause(dm_addresses))

        # Filter events to only channels where the agent is a member
        if member:
            member_channel_names = db.execute(
                select(ChannelRecord.name).where(
                    ChannelRecord.workspace_id == workspace_id,
                    ChannelRecord.id.in_(
                        select(ChannelMember.channel_id).where(ChannelMember.agent_name == member)
                    ),
                )
            ).scalars().all()
            channel_targets = [f"channel/{name}" for name in member_channel_names]
            if channel_targets:
                query = query.where(EventRecord.target.in_(channel_targets))
            else:
                # Agent is not a member of any channel — return empty
                return PollResult([], None, None, empty_membership=True)

        if conversation:
            parts = [p.strip() for p in conversation.split(",", 1)]
            if len(parts) != 2 or not parts[0] or not parts[1]:
                return PollResult([], None, None, invalid_conversation=True)
            a, b = parts
            query = query.where(
                EventRecord.visibility == "direct",
                ~EventRecord.target.startswith("channel/"),
                or_(
                    and_(EventRecord.source == a, EventRecord.target == b),
                    and_(EventRecord.source == b, EventRecord.target == a),
                ),
            )

        after_position = None
        if after:
            cursor_row = db.execute(
                select(EventRecord.timestamp, EventRecord.id).where(
                    EventRecord.network_id == workspace_id, EventRecord.id == after,
                )
            ).one_or_none()
            if cursor_row is not None:
                after_position = {"id": cursor_row.id, "timestamp": cursor_row.timestamp}
                # Use (timestamp, id) tuple to avoid skipping/duplicating events with the same timestamp.
                # The implied `timestamp >=` bound is what lets PostgreSQL range-scan
                # (network_id, timestamp): it cannot use the OR alone, and without
                # it every at-head poll walked the workspace's entire history.
                query = query.where(
                    EventRecord.timestamp >= cursor_row.timestamp,
                    or_(
                        EventRecord.timestamp > cursor_row.timestamp,
                        and_(EventRecord.timestamp == cursor_row.timestamp, EventRecord.id > cursor_row.id),
                    )
                )

        if before:
            cursor_row = db.execute(
                select(EventRecord.timestamp, EventRecord.id).where(
                    EventRecord.network_id == workspace_id, EventRecord.id == before,
                )
            ).one_or_none()
            if cursor_row is not None:
                query = query.where(
                    EventRecord.timestamp <= cursor_row.timestamp,
                    or_(
                        EventRecord.timestamp < cursor_row.timestamp,
                        and_(EventRecord.timestamp == cursor_row.timestamp, EventRecord.id < cursor_row.id),
                    )
                )

        if target:
            query = query.where(EventRecord.target == target)

        if channel:
            query = query.where(EventRecord.target == f"channel/{channel}")

        split_types = None
        if type:
            matching = None if type in POLL_PREFIXES else _workspace_types_matching(db, workspace_id, type)
            if matching is not None and len(matching) <= 1:
                # One concrete type (or none): equality lets PostgreSQL range-scan
                # (network_id, type, ...) instead of reading every other type.
                query = query.where(EventRecord.type.in_(matching))
            elif matching is not None and (target or channel):
                # Several types in one thread: an IN list makes PostgreSQL read
                # and sort the whole thread (258k rows), and the prefix filter
                # walks the workspace's timestamp index until it finds enough of
                # this thread's rows (10-30 s once the thread goes quiet,
                # 2026-11-25). Instead read each type's newest rows through
                # (network_id, type, target, timestamp) and merge (see below).
                split_types = sorted(matching)
            else:
                # Workspace-wide: the prefix filter walks the timestamp index,
                # which finds recent messages quickly.
                query = query.where(_event_type_filter(type))

        if exclude_message_types:
            excluded = [t.strip() for t in exclude_message_types.split(",") if t.strip()]
            if excluded:
                # payload->>'message_type' — NULL (missing key / non-message event)
                # must be kept, so the NOT IN check alone is not enough.
                message_type = EventRecord.payload["message_type"].as_string()
                query = query.where(
                    or_(message_type.is_(None), message_type.notin_(excluded))
                )

        if target_agents:
            # Return only events routed to this agent — mirrors the adapter's
            # client-side `target_agents` filter so agents stop pulling the whole
            # network's traffic and discarding ~(N-1)/N of it.
            #
            # The set matches exactly what the adapter keeps (verified against live
            # traffic — this filter == the client filter for every agent):
            #   • events whose metadata.target_agents contains this agent, PLUS
            #   • *untargeted human* messages (no target_agents key) — the adapter
            #     broadcasts those.
            # Untargeted *agent/system* messages are the bulk of a busy workspace's
            # traffic (agent-to-agent chatter) and the adapter always discards them
            # when they carry no target list, so returning them was the difference
            # between "filter is correct" and "filter actually reduces load". They
            # are excluded here. Events targeted at *other* agents and the
            # `["__no_response__"]` sentinel are excluded too.
            if db.bind.dialect.name == "postgresql":
                # `@>` array containment (GIN-friendly); `? 'target_agents'` detects
                # the untargeted case, scoped to human senders.
                query = query.where(
                    or_(
                        EventRecord.metadata_.contains({"target_agents": [target_agents]}),
                        and_(
                            EventRecord.source.startswith("human:"),
                            ~EventRecord.metadata_.has_key("target_agents"),
                        ),
                    )
                )
            else:
                # SQLite (tests): no JSONB operators — fall back to a text match.
                # Over-inclusive on the containment side but safe; the adapter
                # re-filters client-side.
                meta_text = cast(EventRecord.metadata_, Text)
                query = query.where(
                    or_(
                        meta_text.like(f'%"{target_agents}"%'),
                        and_(
                            EventRecord.source.startswith("human:"),
                            meta_text.notlike('%target_agents%'),
                        ),
                    )
                )

        if search:
            # Search within payload JSON for content field (works with both JSONB and JSON)
            query = query.where(
                cast(EventRecord.payload, Text).ilike(f"%{search}%")
            )

        # Head-cursor snapshot for target_agents polls. When we filter to one
        # agent's events, the last *returned* event can lag far behind the stream
        # tip (most traffic is for other agents), so a naive "cursor = last event"
        # would make the agent re-scan the same range every poll — reintroducing
        # the O(traffic) scan we're trying to remove. Capture the tip of the
        # *unfiltered* (network+type[+channel/target]) stream BEFORE running the
        # main query so the client can skip past other agents' events once it has
        # drained its own. Snapshotting first guarantees we never advance past an
        # event the main query didn't get to see (at worst a harmless re-scan).
        head_snapshot = head() if head else None

        def ordered(q, model=EventRecord):
            if sort == "desc":
                return q.order_by(model.timestamp.desc(), model.id.desc()).limit(limit + 1)
            return q.order_by(model.timestamp.asc(), model.id.asc()).limit(limit + 1)

        if split_types:
            # One ordered, limited index scan per type, then merge: the result is
            # the same page the prefix filter would return.
            parts = [ordered(query.where(EventRecord.type == t)).subquery() for t in split_types]
            merged = union_all(*[select(part) for part in parts]).subquery()
            merged_event = aliased(EventRecord, merged)
            query = ordered(select(merged_event), merged_event)
        else:
            query = ordered(query)
        rows = db.execute(query).scalars().all()

        return PollResult(rows, after_position, head_snapshot)

    def find_stream_head(self, scope: StreamScope, types: str | None = None):
        import hashlib
        import json
        from app import cache
        from app.services.poll_queries import HEAD_SETTLE_MS, poll_generation, time

        db, workspace_id, prefix = self.db, self.workspace_id, types
        channel, target = scope.channel, scope.target
        scope = json.dumps([str(workspace_id), prefix, channel, target], separators=(',', ':'))
        key = 'v1events:stream-head:' + hashlib.sha256(scope.encode()).hexdigest() + ':' + poll_generation(workspace_id)

        def fetch():
            # Only settled events: one still being routed or committed may become
            # visible later with an earlier timestamp, and a cursor already past it
            # would skip it for good.
            settled = int(time.time() * 1000) - HEAD_SETTLE_MS
            query = select(EventRecord.id, EventRecord.timestamp).where(
                EventRecord.network_id == workspace_id, EventRecord.timestamp <= settled)
            if prefix:
                query = query.where(_event_type_filter(prefix))
            if channel:
                query = query.where(EventRecord.target == 'channel/' + channel)
            elif target:
                query = query.where(EventRecord.target == target)
            row = db.execute(query.order_by(EventRecord.timestamp.desc(), EventRecord.id.desc()).limit(1)).first()
            return {'id': row.id, 'timestamp': row.timestamp} if row else None

        # Null heads are cached too: streams that have never had an event are a
        # common source of repeated cursor-free polls. External SQL writers are
        # bounded by this TTL even if they bypass the ORM commit hook.
        return cache.json_singleflight(key, 1.0, fetch)
