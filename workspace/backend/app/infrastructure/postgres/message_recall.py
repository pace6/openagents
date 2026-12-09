"""Read work triggered by a message, and publish a committed recall."""

import json

from sqlalchemy import select

from app import cache
from app.business.conversations import Message
from app.infrastructure.postgres.conversations import _scope_state
from app.models import ApprovalRequest
from app.services.event_delivery import event_payload, invalidate_poll_cache
from app.services.event_store import EventMatch, EventStore, Like, Projection, ReplyTo, Service, Whole, WorkspaceEvents


class PostgresRecallFacts:
    def work_started(self, message_id: str) -> bool:
        scope = _scope_state.get().store
        approval = scope.db.execute(select(ApprovalRequest.id).where(
            ApprovalRequest.workspace_id == scope.workspace_id,
            ApprovalRequest.policy_requirements["trigger_event_id"].astext == message_id,
        ).limit(1)).first()
        store = EventStore(scope.db, scope.workspace_id, Service())
        reply = store.read_events(
            WorkspaceEvents(), Whole(), EventMatch(source=Like("openagents:%"), relation=ReplyTo(message_id)),
            Projection.EXISTS,
        )
        return bool(approval or reply)


def publish_recall(notice: Message) -> None:
    invalidate_poll_cache(notice.network_id, "workspace.message.posted")
    snapshot = event_payload(notice)
    del snapshot["visibility"]
    try:
        cache.publish_event(f"ws:{notice.network_id}:events", json.dumps(snapshot, default=str).encode())
    except Exception:
        pass
