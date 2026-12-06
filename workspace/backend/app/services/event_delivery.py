"""Snapshot, publication and task helpers shared by message entry paths."""

import hashlib
import json
import logging

from app import cache
from app.business.conversations import Message
from app.database import SessionLocal
from app.models import Workspace
from app.services.virtual_rooms import public_metadata


logger = logging.getLogger(__name__)


def publish_notices(workspace_id, notices):
    for notice in sorted(notices, key=lambda row: (row.timestamp, row.id)):
        snapshot = event_payload(notice)
        del snapshot["visibility"]  # The notice feed has always omitted this field.
        cache.publish_event(f"ws:{workspace_id}:events", json.dumps(
            snapshot, default=str, separators=(",", ":"),
        ).encode())


def publish_message_feed(workspace_id, snapshot, notices=()):
    cache.publish_event(f"ws:{workspace_id}:events", json.dumps(
        snapshot, default=str, separators=(",", ":"),
    ).encode())
    publish_notices(workspace_id, notices)


def event_payload(event):
    metadata = event.metadata if isinstance(event, Message) else event.metadata_
    return {
        "id": event.id,
        "type": event.type,
        "source": event.source,
        "target": event.target,
        "payload": event.payload,
        "metadata": public_metadata(event.target, metadata),
        "timestamp": event.timestamp,
        "visibility": event.visibility,
    }


# ---------------------------------------------------------------------------
# Poll-cache invalidation
# ---------------------------------------------------------------------------

def poll_filter_hash(
    workspace_id: str,
    target: str = "",
    channel: str = "",
    event_type: str = "",
    conversation: str = "",
    sort: str = "asc",
    limit=50,
    exclude_message_types: str = "",
    viewer_scope: str = "",
) -> str:
    """Canonical per-filter hash, shared by poll_events (head/at-head key
    construction) and poll_cache_keys_for (invalidation) so the two can
    never drift apart.

    exclude_message_types joins the hash only when set — filters without it
    keep the legacy 7-field hash, which the enumerated invalidation patterns
    (adapter polls, which never pass the param) rely on.
    """
    parts = [
        workspace_id, target or "", channel or "",
        event_type or "", conversation or "",
        sort or "asc", str(limit),
    ]
    if exclude_message_types:
        parts.append(exclude_message_types)
    if viewer_scope:
        # Person-scoped results (DM privacy) — one person's cached page must
        # never be served to another. Appended only when set so the machine
        # hashes enumerated by poll_cache_keys_for stay unchanged.
        parts.append("viewer=" + viewer_scope)
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def poll_cache_keys_for(workspace_id: str, event_type: str = ""):
    """Return the (head_tracker_key, at_head_key) pairs that should be
    invalidated when a new event is persisted in *workspace_id*.

    Agents poll with a small set of well-known filter combinations.
    Rather than a wildcard scan we enumerate the patterns the adapters
    actually use:

    1. ``type=workspace.message.posted, sort=asc, limit=500`` — the
       main message poll in ``workspace-client.js:pollPending``.
    2. ``type=workspace.agent.control, target=openagents:*, sort=asc,
       limit=50`` — the control-event poll.
    3. The same as (1) with ``sort=desc, limit=1`` — ``getHeadEventId``.

    We also include variants with common limits (50, 100, 500) and both
    sort orders so we don't miss any.
    """
    keys = []

    # Build the same filter_parts the poll endpoint uses:
    #   [workspace_id, target, channel, type, conversation, sort, limit]
    common_filters = []

    if event_type.startswith("workspace.message"):
        for sort in ("asc",):
            for limit in (500,):
                common_filters.append(
                    (workspace_id, "", "", "workspace.message.posted", "", sort, str(limit))
                )
        # getHeadEventId uses sort=desc, limit=1
        common_filters.append(
            (workspace_id, "", "", "workspace.message.posted", "", "desc", "1")
        )

    elif event_type.startswith("workspace.agent.control"):
        for limit in (50, 500):
            common_filters.append(
                (workspace_id, "", "", "workspace.agent.control", "", "asc", str(limit))
            )

    # Always invalidate the untyped "all events" poll pattern too
    for sort in ("asc", "desc"):
        for limit in (50, 500):
            common_filters.append(
                (workspace_id, "", "", "", "", sort, str(limit))
            )

    for ws, tgt, ch, typ, conv, sort, limit in common_filters:
        fh = poll_filter_hash(ws, tgt, ch, typ, conv, sort, limit)
        keys.append(("v1events:head:" + fh, "v1events:athead:" + fh))

    return keys


def invalidate_poll_cache(workspace_id: str, event_type: str = ""):
    """Delete head-tracker and at-head cache entries so polling agents
    see newly posted events immediately instead of receiving a stale
    cached-empty response."""
    for head_key, athead_key in poll_cache_keys_for(workspace_id, event_type):
        try:
            cache.delete_key(head_key)
        except Exception:
            pass
        try:
            cache.delete_key(athead_key)
        except Exception:
            pass


def notify_posted_people(workspace_id, snapshot):
    # Bot-addressed notifications still run through the existing fanout path.
    if not snapshot["source"].startswith("openagents:"):
        try:
            from app.services.people_notify import notify_people_for_event

            with SessionLocal() as db:
                workspace = db.get(Workspace, workspace_id)
                if workspace is not None:
                    notify_people_for_event(db, workspace, snapshot)
        except Exception:
            logger.exception("Could not write notifications for posted event")


def publish_event_snapshot(workspace_id, snapshot, notices=(), *, invalidate=True):
    if invalidate:
        try:
            invalidate_poll_cache(workspace_id, snapshot["type"])
        except Exception:
            pass
    try:
        publish_message_feed(workspace_id, snapshot, notices)
    except Exception:
        pass


def schedule_event_fanout(background_tasks, workspace_id, snapshot):
    from app.services.push import fanout_for_event

    background_tasks.add_task(fanout_for_event, workspace_id, snapshot)
    if (snapshot["metadata"] or {}).get("routing_deferred"):
        from app.services.deferred_routing import route_deferred
        background_tasks.add_task(route_deferred, workspace_id, snapshot["id"])


def schedule_message_followups(background_tasks, workspace_id, snapshot, *, builder_progress=None):
    from app.services.cloud_agent import invoke_cloud_agents
    from app.services.integrations import relay_for_event
    from app.services.watches import notify_watchers
    from app.services.workflow import advance_workflow

    background_tasks.add_task(invoke_cloud_agents, workspace_id, snapshot)
    if builder_progress is not None:
        background_tasks.add_task(builder_progress, workspace_id, snapshot)
    for followup in (advance_workflow, relay_for_event, notify_watchers):
        background_tasks.add_task(followup, workspace_id, snapshot)


def notify_hosted_reply(workspace_id, snapshot):
    try:
        from app.services.push import fanout_for_event

        fanout_for_event(workspace_id, snapshot)
    except Exception:
        logger.exception("cloud_agent: push fan-out failed for %s", snapshot["source"])


def deliver_posted_snapshot(workspace_id, snapshot, notices):
    notify_posted_people(workspace_id, snapshot)
    publish_event_snapshot(workspace_id, snapshot, notices)
