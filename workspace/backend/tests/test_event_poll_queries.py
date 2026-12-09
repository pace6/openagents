"""PostgreSQL cases of the event-store reads behind GET /v1/events.

The inbox recipient filter, the event-type skip scan and the message-type filter exist
only as PostgreSQL SQL, so these cases run on PostgreSQL with their original inputs.
"""
import time
from uuid import uuid4

import pytest
from sqlalchemy import event as sa_event

from app.boundary.conversations import conversation_reads
from app.business.conversations import Poll
from app.models import EventRecord

pytestmark = pytest.mark.postgres


def now_ms():
    return int(time.time() * 1000)


def token(workspace):
    return {"X-Workspace-Token": workspace["token"]}


def poll_type(client, workspace, event_type, **params):
    response = client.get("/v1/events", params={"network": workspace["id"], "type": event_type, **params},
                          headers=token(workspace))
    assert response.status_code == 200
    return [e["payload"]["content"] for e in response.json()["data"]["events"]]


def inbox_poll(after, event_type=None, limit=20):
    return Poll(None, None, None, None, after, None, "asc", limit, event_type, None, None, set(), None)


def capture_event_selects(db):
    seen = []

    def capture(conn, cursor, statement, *args):
        if "FROM events" in statement and "ORDER BY" in statement:
            seen.append(statement)

    sa_event.listen(db.bind, "before_cursor_execute", capture)
    return seen, lambda: sa_event.remove(db.bind, "before_cursor_execute", capture)


def seed_inbox_rows(db, workspace):
    ch = f"channel/{workspace['channel']['name']}"
    rows = [
        ("ev-a", ["alpha"], "human:user1"),
        ("ev-b", ["beta"], "human:user1"),
        ("ev-ab", ["alpha", "beta"], "human:user1"),
        ("ev-human-none", None, "human:user1"),
        ("ev-agent-none", None, "openagents:beta"),
        ("ev-noresp", ["__no_response__"], "human:user1"),
    ]
    for i, (eid, targets, source) in enumerate(rows):
        meta = {"quoted_bot": "alpha"}
        if targets is not None:
            meta["target_agents"] = targets
        db.add(EventRecord(id=eid, network_id=workspace["id"], type="workspace.message.posted", source=source,
                           target=ch, payload={"content": eid, "message_type": "chat"}, metadata_=meta,
                           timestamp=1_000 + i))
    db.commit()


def seed_after_cursor_rows(db, workspace):
    items = []
    for timestamp, recipients in enumerate((["agent"], ["agent"], None, ["someone-else"]), 1):
        row = EventRecord(id=str(uuid4()), network_id=workspace["id"], type="workspace.message.posted",
                          source="human:person@example.test", target="channel/room", timestamp=timestamp,
                          visibility="channel", payload={"content": f"Message {timestamp}"},
                          metadata_={"target_agents": recipients} if recipients else {})
        items.append(row.id)
        db.add(row)
    db.commit()
    return items


@pytest.mark.parametrize("case", ["named-agent-only", "after-the-agents-cursor"])
def test_inbox_returns_only_rows_naming_the_agent_after_its_cursor(db, workspace, case):
    if case == "named-agent-only":
        seed_inbox_rows(db, workspace)
        with conversation_reads(db, workspace["id"], head=lambda: None) as operations:
            page = operations.take_inbox("alpha", inbox_poll(None, "workspace.message.posted", 50))
        assert {row.id for row in page.rows} == {"ev-a", "ev-ab"}
    else:
        items = seed_after_cursor_rows(db, workspace)
        with conversation_reads(db, workspace["id"], head=lambda: None) as operations:
            page = operations.take_inbox("agent", inbox_poll(items[0]))
        assert [row.id for row in page.rows] == [items[1]]


def test_a_message_saved_late_and_stamped_earlier_still_reaches_its_agent(client, workspace, db):
    net, ch = workspace["id"], f"channel/{workspace['channel']['name']}"
    now = now_ms()

    def add(eid, targets, ts):
        db.add(EventRecord(id=eid, network_id=net, type="workspace.message.posted", source="human:user1",
                           target=ch, payload={"content": eid, "message_type": "chat"},
                           metadata_={"target_agents": targets}, timestamp=ts))
        db.commit()

    def poll(after=None):
        params = {"network": net, "type": "workspace.message.posted", "target_agents": "alpha"}
        if after:
            params["after"] = after
        return client.get("/v1/events", params=params, headers=token(workspace)).json()["data"]

    add("ev-old", ["alpha"], now - 60_000)
    first = poll()
    add("ev-other", ["beta"], now - 1_000)        # someone else's message, visible at once
    second = poll(first["next_cursor"])            # alpha polls while its own message is still routing
    add("ev-late", ["alpha"], now - 2_000)         # saved late, stamped before ev-other
    third = poll(second["next_cursor"])
    assert "ev-late" in [e["id"] for e in third["events"]]


def test_a_type_prefix_matches_with_like_semantics(client, db, workspace):
    from app.services.event_store import _workspace_types_matching as workspace_types_matching
    for i, kind in enumerate(["workspace.message.posted", "workspace.messageX", "workspace.user.heartbeat",
                              "workspace.toolXresult", "workspace.tool_result"]):
        db.add(EventRecord(id=str(uuid4()), network_id=workspace["id"], source="openagents:a", target="channel/general",
                           timestamp=now_ms() + i, type=kind, visibility="channel", payload={"content": kind}))
    db.commit()
    assert set(workspace_types_matching(db, workspace["id"], "workspace.message")) == {
        "workspace.message.posted", "workspace.messageX"}
    # '_' is a single-character wildcard in LIKE, as before.
    assert set(workspace_types_matching(db, workspace["id"], "workspace.tool_")) == {
        "workspace.toolXresult", "workspace.tool_result"}
    assert set(poll_type(client, workspace, "workspace.message")) >= {"workspace.message.posted", "workspace.messageX"}
    assert poll_type(client, workspace, "workspace.nothing") == []

    channel_name = workspace["channel"]["name"]
    for etype in ("workspace.message.posted", "workspace.session.created"):
        client.post("/v1/events", json={
            "type": etype, "source": "openagents:agent-alpha", "target": f"channel/{channel_name}",
            "payload": {}, "network": workspace["id"],
        }, headers=token(workspace))
    response = client.get("/v1/events", params={"network": workspace["id"], "type": "workspace.session"},
                          headers=token(workspace))
    events = response.json()["data"]["events"]
    assert len(events) == 1
    assert events[0]["type"] == "workspace.session.created"


def test_cursor_ties_keep_exactly_the_newer_or_older_rows(client, db, workspace):
    base = now_ms()
    # Two events share the cursor's timestamp: only the one with the larger id is newer.
    for event_id, ts, content in [("a-tie", base, "cursor"), ("b-tie", base, "same-ms-after"),
                                  ("c", base - 5, "older"), ("d", base + 1, "newer-1"), ("e", base + 2, "newer-2")]:
        db.add(EventRecord(id=event_id, network_id=workspace["id"], source="openagents:a", target="channel/general",
                           timestamp=ts, type="workspace.message.posted", visibility="channel",
                           payload={"content": content}))
    db.add(EventRecord(id="hb", network_id=workspace["id"], source="human:x", target="channel/general",
                       timestamp=base + 3, type="workspace.user.heartbeat", visibility="channel",
                       payload={"content": "hb"}))
    db.commit()
    assert poll_type(client, workspace, "workspace.message", after="a-tie") == [
        "same-ms-after", "newer-1", "newer-2"]
    assert poll_type(client, workspace, "workspace.message", before="d", sort="desc") == [
        "same-ms-after", "cursor", "older"]


def test_a_room_read_merges_per_type_scans_and_a_workspace_read_keeps_the_prefix_filter(client, db, workspace):
    base = now_ms()
    rows = [("mt-0", "workspace.message.posted", "general", base),
            ("mt-1", "workspace.message.status", "general", base + 1),
            ("mt-2", "workspace.message.posted", "general", base + 2),
            ("mt-3", "workspace.message.posted", "other", base + 3),
            ("mt-4", "workspace.message.status", "general", base + 4)]
    for event_id, kind, ch, ts in rows:
        db.add(EventRecord(id=event_id, network_id=workspace["id"], source="openagents:a", target=f"channel/{ch}",
                           timestamp=ts, type=kind, visibility="channel", payload={"content": event_id}))
    db.commit()

    seen, stop = capture_event_selects(db)
    try:
        newest = poll_type(client, workspace, "workspace.message", channel="general", sort="desc")
        oldest_two = poll_type(client, workspace, "workspace.message", channel="general", limit=2)
        after = poll_type(client, workspace, "workspace.message", channel="general", after="mt-1")
    finally:
        stop()
    assert newest == ["mt-4", "mt-2", "mt-1", "mt-0"]
    assert oldest_two == ["mt-0", "mt-1"]
    assert after == ["mt-2", "mt-4"]
    assert any("UNION ALL" in q for q in seen) and not any(
        "LIKE" in q.split("ORDER BY")[0] and "type" in q for q in seen if "UNION" in q)

    seen, stop = capture_event_selects(db)
    try:
        got = poll_type(client, workspace, "workspace.message", sort="desc")
    finally:
        stop()
    assert got[:2] == ["mt-4", "mt-3"]
    assert any("LIKE" in q for q in seen) and not any("UNION" in q for q in seen)


def post_message(client, workspace, content, message_type=None):
    payload = {"content": content}
    if message_type is not None:
        payload["message_type"] = message_type
    response = client.post("/v1/events", json={
        "type": "workspace.message.posted", "source": "openagents:agent-alpha",
        "target": f"channel/{workspace['channel']['name']}", "payload": payload, "network": workspace["id"],
    }, headers=token(workspace))
    assert response.status_code == 200


def message_contents(client, workspace, *, status=200, **params):
    response = client.get("/v1/events", params={"network": workspace["id"], "type": "workspace.message", **params},
                          headers=token(workspace))
    if status is not None:
        assert response.status_code == status
    return [e["payload"].get("content") for e in response.json()["data"]["events"]]


@pytest.mark.parametrize("case", ["listed-types", "limit-window", "blank-list"])
def test_listed_message_types_are_left_out_of_the_page(client, workspace, case):
    if case == "listed-types":
        post_message(client, workspace, "real question", "chat")
        post_message(client, workspace, "step 1", "thinking")
        post_message(client, workspace, "running tool", "status")
        post_message(client, workspace, "todo list", "todos")
        post_message(client, workspace, "no explicit type")
        contents = message_contents(client, workspace, exclude_message_types="thinking,status,todos")
        assert "real question" in contents
        assert "no explicit type" in contents
        assert "step 1" not in contents
        assert "running tool" not in contents
        assert "todo list" not in contents
    elif case == "limit-window":
        post_message(client, workspace, "user question", "chat")
        for i in range(10):
            post_message(client, workspace, f"status {i}", "status")
        assert "user question" not in message_contents(client, workspace, status=None, sort="desc", limit=5)
        assert "user question" in message_contents(client, workspace, status=None, sort="desc", limit=5,
                                                    exclude_message_types="thinking,status,todos")
    else:
        post_message(client, workspace, "hello", "status")
        assert "hello" in message_contents(client, workspace, exclude_message_types=" , ")
