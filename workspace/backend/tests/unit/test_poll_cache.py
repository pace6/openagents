"""Check both scopes of the Boundary response cache without a database."""

from dataclasses import replace

import pytest

from app import cache
from app.boundary.poll_cache import cached_poll
from app.business.conversations import Poll
from app.response import success_response
from app.services.poll_queries import _generation_key


@pytest.mark.parametrize("scope", ["channel", "target"])
def test_scoped_poll_sees_a_commit_inside_the_cached_empty_pages_ttl(monkeypatch, scope):
    entries = {}
    events = []
    workspace = "workspace"
    monkeypatch.setattr(cache, "get_bytes", entries.get)
    monkeypatch.setattr(cache, "set_bytes", lambda key, value, ttl_seconds: entries.__setitem__(key, value))
    monkeypatch.setattr(cache, "_lazy_client", lambda: None)

    def commit(content):
        events.append({"id": content, "payload": {"content": content}})
        # The existing after-commit hook writes a fresh generation for each event write.
        entries[_generation_key(workspace)] = bytes([len(events)])

    channel = "general" if scope == "channel" else None
    target = "channel/general" if scope == "target" else None
    query = Poll(channel, target, None, None, None, None, "asc", 50, "workspace.message", None, None, set(), None)

    def read(request):
        def load():
            after = next((i + 1 for i, row in enumerate(events) if row["id"] == request.after), 0)
            page = events[after:]
            return success_response({
                "events": page,
                "oldest_id": page[0]["id"] if page else None,
                "newest_id": page[-1]["id"] if page else None,
                "has_more": False,
            })

        return cached_poll(workspace, request, None, None, load)["data"]

    commit("hello")
    cursor = read(query)["newest_id"]
    assert cursor
    caught_up = replace(query, after=cursor)
    assert read(caught_up)["events"] == []
    assert any(key.startswith("v1events:athead:") for key in entries)

    commit("reply")

    assert [event["payload"]["content"] for event in read(caught_up)["events"]] == ["reply"]
