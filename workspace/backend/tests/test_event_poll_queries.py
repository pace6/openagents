"""PostgreSQL cases of the event-store reads behind GET /v1/events.

The inbox recipient filter, the event-type skip scan and the message-type filter exist
only as PostgreSQL SQL, so these cases run on PostgreSQL with their original inputs,
against the read the poll route reaches.
"""
import time
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import event as sa_event

from app.boundary.conversations import conversation_reads
from app.boundary.network_events import poll_network_events
from app.business.conversations import Poll
from app.models import EventRecord
from app.services.access_model import Principal

pytestmark = pytest.mark.postgres


def now_ms():
    return int(time.time() * 1000)


def query(event_type=None, *, channel=None, after=None, before=None, sort=None, limit=50, exclude=None):
    return Poll(channel, None, None, None, after, before, sort, limit, event_type, None, exclude, set(), None)


def machine(workspace):
    return Principal("machine", workspace_id=workspace["id"])


def network_rows(db, workspace, request):
    return poll_network_events(db, workspace["id"], machine(workspace), request).rows[:request.limit]


def room_rows(db, workspace, request):
    with conversation_reads(db, workspace["id"], viewer=machine(workspace), head=lambda: None) as reads:
        return reads.read_room(request).rows[:request.limit]


def contents(rows):
    return [row.payload.get("content") for row in rows]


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


def test_a_message_saved_late_and_stamped_earlier_still_reaches_its_agent(workspace, db):
    """Inbox.after uses PostgreSQL's recipient filter and the settled stream head for the cursor."""
    net, ch = workspace["id"], f"channel/{workspace['channel']['name']}"
    now = now_ms()

    def add(eid, targets, ts):
        db.add(EventRecord(id=eid, network_id=net, type="workspace.message.posted", source="human:user1",
                           target=ch, payload={"content": eid, "message_type": "chat"},
                           metadata_={"target_agents": targets}, timestamp=ts))
        db.commit()

    def poll(after=None):
        with conversation_reads(db, net, viewer=machine(workspace)) as operations:
            return operations.take_inbox("alpha", inbox_poll(after, "workspace.message.posted", 50))

    add("ev-old", ["alpha"], now - 60_000)
    first = poll()
    add("ev-other", ["beta"], now - 1_000)        # someone else's message, visible at once
    second = poll(first.next_cursor)             # alpha polls while its own message is still routing
    add("ev-late", ["alpha"], now - 2_000)         # saved late, stamped before ev-other
    third = poll(second.next_cursor)
    assert "ev-late" in [event.id for event in third.rows]


def test_a_type_prefix_matches_with_like_semantics(db, workspace):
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
    assert set(contents(network_rows(db, workspace, query("workspace.message")))) >= {
        "workspace.message.posted", "workspace.messageX"}
    assert contents(network_rows(db, workspace, query("workspace.nothing"))) == []

    channel = f"channel/{workspace['channel']['name']}"
    for i, kind in enumerate(("workspace.message.posted", "workspace.session.created")):
        db.add(EventRecord(id=str(uuid4()), network_id=workspace["id"], type=kind, source="openagents:agent-alpha",
                           target=channel, payload={}, timestamp=now_ms() + 10 + i))
    db.commit()
    events = network_rows(db, workspace, query("workspace.session"))
    assert len(events) == 1
    assert events[0].type == "workspace.session.created"


def test_cursor_ties_keep_exactly_the_newer_or_older_rows(db, workspace):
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
    assert contents(network_rows(db, workspace, query("workspace.message", after="a-tie"))) == [
        "same-ms-after", "newer-1", "newer-2"]
    assert contents(network_rows(db, workspace, query("workspace.message", before="d", sort="desc"))) == [
        "same-ms-after", "cursor", "older"]


@pytest.mark.parametrize("case", ["hidden-room", "other-peoples-dm"])
def test_workspace_search_respects_the_viewers_hidden_rooms(db, workspace, case):
    """NetworkEvents.page combines the hidden-room filter with a PostgreSQL JSONB search."""
    if case == "other-peoples-dm":
        # A plain read or search leaves out a DM between two other people.
        adam, mia, vic = "human:adam@acme.test", "human:mia@acme.test", "human:vic@acme.test"
        for i, (source, target, content) in enumerate(((mia, adam, "secret plan"), (adam, mia, "sounds good"))):
            db.add(EventRecord(id=str(uuid4()), network_id=workspace["id"], source=source, target=target,
                               timestamp=now_ms() + i, type="workspace.message.posted", visibility="direct",
                               payload={"content": content}))
        db.commit()
        for request in (query("workspace.message"), replace(query("workspace.message"), search="secret")):
            for viewer, sees in ((vic, False), (adam, True)):
                principal = Principal("human", email=viewer.removeprefix("human:"), workspace_id=workspace["id"])
                page = poll_network_events(db, workspace["id"], principal, replace(request, dm_addresses=[viewer]))
                assert ("secret plan" in contents(page.rows)) is sees
        return
    private = "channel/secret-3"
    public = "channel/general"
    for i, (target, content) in enumerate(((private, "the launch codes"), (public, "launch schedule"))):
        db.add(EventRecord(id=str(uuid4()), network_id=workspace["id"], source="human:mia@acme.test",
                           target=target, timestamp=1_000 + i, type="workspace.message.posted",
                           visibility="channel", payload={"content": content}))
    db.commit()
    request = replace(query("workspace.message"), search="launch")
    outsider = Principal("human", email="adam@acme.test", workspace_id=workspace["id"])
    outsider_page = poll_network_events(db, workspace["id"], outsider, replace(request, hidden_targets={private}))
    assert [row.target for row in outsider_page.rows] == [public]
    assert [row.target for row in network_rows(db, workspace, request)] == [private, public]


def test_a_room_read_merges_per_type_scans_and_a_workspace_read_keeps_the_prefix_filter(db, workspace):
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
        newest = contents(room_rows(db, workspace, query("workspace.message", channel="general", sort="desc")))
        oldest_two = contents(room_rows(db, workspace, query("workspace.message", channel="general", limit=2)))
        after = contents(room_rows(db, workspace, query("workspace.message", channel="general", after="mt-1")))
    finally:
        stop()
    assert newest == ["mt-4", "mt-2", "mt-1", "mt-0"]
    assert oldest_two == ["mt-0", "mt-1"]
    assert after == ["mt-2", "mt-4"]
    assert any("UNION ALL" in q for q in seen) and not any(
        "LIKE" in q.split("ORDER BY")[0] and "type" in q for q in seen if "UNION" in q)

    seen, stop = capture_event_selects(db)
    try:
        got = contents(network_rows(db, workspace, query("workspace.message", sort="desc")))
    finally:
        stop()
    assert got[:2] == ["mt-4", "mt-3"]
    assert any("LIKE" in q for q in seen) and not any("UNION" in q for q in seen)


def add_message(db, workspace, content, message_type=None, *, order):
    payload = {"content": content}
    if message_type is not None:
        payload["message_type"] = message_type
    db.add(EventRecord(id=str(uuid4()), network_id=workspace["id"], type="workspace.message.posted",
                       source="openagents:agent-alpha", target=f"channel/{workspace['channel']['name']}",
                       payload=payload, timestamp=now_ms() + order))


@pytest.mark.parametrize("case", ["listed-types", "limit-window", "blank-list"])
def test_listed_message_types_are_left_out_of_the_page(db, workspace, case):
    if case == "listed-types":
        for order, (content, kind) in enumerate([("real question", "chat"), ("step 1", "thinking"),
                                                 ("running tool", "status"), ("todo list", "todos"),
                                                 ("no explicit type", None)]):
            add_message(db, workspace, content, kind, order=order)
        db.commit()
        seen = contents(network_rows(db, workspace, query("workspace.message", exclude="thinking,status,todos")))
        assert "real question" in seen
        assert "no explicit type" in seen
        assert "step 1" not in seen
        assert "running tool" not in seen
        assert "todo list" not in seen
    elif case == "limit-window":
        add_message(db, workspace, "user question", "chat", order=0)
        for i in range(10):
            add_message(db, workspace, f"status {i}", "status", order=1 + i)
        db.commit()
        assert "user question" not in contents(
            network_rows(db, workspace, query("workspace.message", sort="desc", limit=5)))
        assert "user question" in contents(network_rows(db, workspace, query(
            "workspace.message", sort="desc", limit=5, exclude="thinking,status,todos")))
    else:
        add_message(db, workspace, "hello", "status", order=0)
        db.commit()
        assert "hello" in contents(network_rows(db, workspace, query("workspace.message", exclude=" , ")))
