"""Read actual run activity; never infer which routine old untagged fires belong to."""
import time

from sqlalchemy.orm import Session
from app.models import RoutineRecord
from app.services.event_store import (
    BetweenTimes,
    EventMatch,
    EventStore,
    ExactTarget,
    Latest,
    Order,
    Projection,
    RoutineFire,
    Service,
    Since,
    WorkspaceEvents,
)
from app.services.routine_backoff import ROUTINE_STUCK_MS, _run_outcome


def routine_runs(db: Session, routine: RoutineRecord, limit: int = 20) -> list[dict]:
    store = EventStore(db, routine.workspace_id, Service())
    fires = store.read_messages(WorkspaceEvents(), Latest(limit), EventMatch(source='system:routine', relation=RoutineFire(routine.id)))
    result = []
    for fire in fires:
        # The queue is shared per agent. The next fire, including another
        # routine's fire, closes this run's response window.
        room = ExactTarget(fire.target)
        next_fire = next(iter(store.read_events(
            room, Since(fire.timestamp, 1, Order.OLDEST_BY_TIME, inclusive=False),
            EventMatch(source='system:routine'), Projection.TIMESTAMP,
        )), None)
        sender = f"openagents:{(fire.payload or {}).get('routine_agent', routine.created_by).removeprefix('openagents:')}"
        window = (BetweenTimes(fire.timestamp, next_fire, 100, Order.NEWEST_BY_TIME) if next_fire is not None
                  else Since(fire.timestamp, 100, Order.NEWEST_BY_TIME, inclusive=False))
        replies = store.read_messages(room, window, EventMatch(source=sender))
        # Classify only the replies before the next fire.
        outcome = _run_outcome(replies)
        answers = [r for r in replies if (r.payload or {}).get('message_type', 'chat') in ('chat', 'error')]
        stale = int(time.time() * 1000) - fire.timestamp >= ROUTINE_STUCK_MS
        status = 'failed' if outcome == 'failed' else 'responded' if outcome == 'ok' else 'unanswered' if next_fire or stale else 'waiting'
        result.append({
            'id': fire.id, 'started_at': fire.timestamp, 'status': status,
            'summary': str((answers[0].payload or {}).get('content') or '')[:2000] if answers else None,
            'channel_name': fire.target.removeprefix('channel/'),
        })
    return result
