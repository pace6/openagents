"""Cache the HTTP representation of a Workspace event poll."""

import hashlib
import json
from collections.abc import Callable

from app import cache
from app.business.conversations import Poll
from app.services.event_delivery import poll_filter_hash
from app.services.poll_queries import poll_generation


POLL_CACHE_TTL_SECONDS = 1.5
EMPTY_CONTROL_POLL_CACHE_TTL_SECONDS = 10.0


def _poll_cache_ttl(event_type, response):
    data = response.get("data", {}) if isinstance(response, dict) else {}
    if (event_type == "workspace.agent.control" and isinstance(data, dict) and data.get("events") == []
            and data.get("has_more") is False):
        return EMPTY_CONTROL_POLL_CACHE_TTL_SECONDS
    return POLL_CACHE_TTL_SECONDS


def cached_poll(workspace_id: str, query: Poll, target_agents: str | None, dm_scope: str | None,
                load_response: Callable):
    """Use the same HTTP envelope for exact and at-head answers."""
    cache_key = None
    athead_cache_key = None
    head_tracker_key = None
    incoming_after = query.after or ""

    def refresh_control_composing(response):
        # The composing hint can change without an event commit.
        if (not query.search and not query.conversation
                and _poll_cache_ttl(query.event_type, response) == EMPTY_CONTROL_POLL_CACHE_TTL_SECONDS):
            from app.composing import has_any_composing

            response["data"].pop("composing", None)
            if has_any_composing(workspace_id):
                response["data"]["composing"] = True
        return response

    if not query.search and not query.member and not target_agents:
        cache_scope = dm_scope or ""
        if query.hidden_targets:
            cache_scope += "|hidden=" + hashlib.sha1(
                "\n".join(sorted(query.hidden_targets)).encode("utf-8")
            ).hexdigest()
        key_parts = [
            workspace_id, query.target or "", query.channel or "", query.event_type or "", query.conversation or "",
            incoming_after, query.before or "", query.sort or "asc", str(query.limit),
        ]
        if query.exclude_message_types:
            key_parts.append(query.exclude_message_types)
        if cache_scope:
            key_parts.append("viewer=" + cache_scope)
        generation = poll_generation(workspace_id)
        key_parts.append("gen=" + generation)
        cache_key = "v1events:full:" + hashlib.sha1("|".join(key_parts).encode("utf-8")).hexdigest()

        # Only a caller at the known head may share the empty answer.
        filter_hash = poll_filter_hash(
            workspace_id, query.target or "", query.channel or "", query.event_type or "", query.conversation or "",
            query.sort or "asc", query.limit, query.exclude_message_types or "", cache_scope,
        )
        head_tracker_key = "v1events:head:" + filter_hash
        athead_cache_key = "v1events:athead:" + filter_hash + ":" + generation

        cached = cache.get_bytes(cache_key)
        if cached is not None:
            try:
                return refresh_control_composing(json.loads(cached))
            except Exception:
                pass
        if query.before is None:
            head_id = cache.get_bytes(head_tracker_key)
            if head_id is not None:
                head_id_str = head_id.decode("utf-8") if isinstance(head_id, bytes) else str(head_id)
                if head_id_str and head_id_str == incoming_after:
                    cached_empty = cache.get_bytes(athead_cache_key)
                    if cached_empty is not None:
                        try:
                            return refresh_control_composing(json.loads(cached_empty))
                        except Exception:
                            pass

    def load_and_track_head():
        response = load_response()
        if cache_key is not None and isinstance(response, dict):
            try:
                data = response.get("data", {})
                # The short empty-membership reply has no cursor fields.
                if "newest_id" not in data:
                    return response
                serialized = json.dumps(response, default=str, separators=(",", ":")).encode("utf-8")
                newest_id = data["newest_id"]
                if data["events"] and newest_id:
                    cache.set_bytes(head_tracker_key, str(newest_id).encode("utf-8"), ttl_seconds=30.0)
                elif not data["events"] and incoming_after and query.before is None:
                    cache.set_bytes(head_tracker_key, incoming_after.encode("utf-8"), ttl_seconds=30.0)
                    cache.set_bytes(athead_cache_key, serialized, ttl_seconds=_poll_cache_ttl(query.event_type, response))
            except Exception:
                pass
        return response

    response = cache.json_singleflight(cache_key, lambda value: _poll_cache_ttl(query.event_type, value),
                                       load_and_track_head, cache_if=lambda value: isinstance(value, dict))
    return refresh_control_composing(response)
