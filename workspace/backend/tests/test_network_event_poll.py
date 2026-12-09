from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.boundary.network_events import poll_network_events
from app.business.conversations import Poll
from app.business.network_events import agent_work_stopped
from app.infrastructure.postgres.stop_history import PostgresStopHistory
from app.models import EventRecord, Workspace
from app.services.access_model import Principal
from app.services.event_store import EventStore, PollMatch, PollScope, PollWindow, Service, Viewer


def check_network_poll_keeps_legacy_statements_and_cursor_order(engine, event_type, expected):
    """The network poll issues the legacy EventStore statements and keeps its cursor order."""
    workspace = str(uuid4())
    event_prefix = f"{workspace}:"
    after, before = f"{event_prefix}c-cursor", f"{event_prefix}z-end"
    expected = [event_prefix + key for key in expected]
    target = "openagents:worker"
    control = "workspace.agent.control"
    with Session(engine) as db:
        db.add(Workspace(id=workspace, name="Network event poll"))
        db.flush()
        db.add_all([
            EventRecord(id=event_prefix + key, network_id=workspace, type=kind, timestamp=stamp,
                        source="human:system", target=recipient, visibility="direct", payload={})
            for key, kind, stamp, recipient in (
                ("b-preceding", control, 10, target),
                ("c-cursor", control, 10, target),
                ("d-equal", control, 10, target),
                ("e-later", control, 15, target),
                ("f-other", control, 16, "openagents:another"),
                ("g-notice", "workspace.agent.notice", 17, target),
                ("z-end", control, 20, target),
            )
        ])
        db.commit()

    viewer = Principal("machine", workspace_id=workspace)
    request = Poll(None, target, None, None, after, before, "desc", 10, event_type,
                   None, None, set(), None)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with Session(engine) as db:
            baseline = EventStore(db, workspace, Viewer(viewer)).read_events(
                PollScope(target, None, None, None),
                PollWindow(after, before, "desc", 10),
                PollMatch(event_type, None, None, None, set(), None),
            )
            assert [row.id for row in baseline.rows] == expected
        legacy_queries = statements[:]
        statements.clear()
        with Session(engine) as db:
            page = poll_network_events(db, workspace, viewer, request)
            assert [row.id for row in page.rows] == expected
            assert page.after_position == {"id": after, "timestamp": 10}
        assert statements == legacy_queries
        assert any("events.timestamp >=" in sql for sql, _ in statements)
        if event_type == "workspace.agent":
            assert any("UNION ALL" in sql for sql, _ in statements)
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def test_network_poll_keeps_legacy_statements_and_cursor_order_for_an_exact_type(engine):
    check_network_poll_keeps_legacy_statements_and_cursor_order(
        engine, "workspace.agent.control", ["e-later", "d-equal"])


@pytest.mark.parametrize(("commands_newer_than_stop", "stopped"), [(49, True), (50, False)])
def test_stop_history_reads_only_the_50_newest_commands_after_the_human_post(
        engine, commands_newer_than_stop, stopped):
    workspace = str(uuid4())
    with Session(engine) as db:
        db.add(Workspace(id=workspace, name="Stop history"))
        db.flush()
        db.add_all([
            EventRecord(id=f"{workspace}:human", network_id=workspace, type="workspace.message.posted",
                        source="human:member", target="channel/room", timestamp=10),
            EventRecord(id=f"{workspace}:stop", network_id=workspace, type="workspace.agent.control",
                        source="human:member", target="openagents:worker", timestamp=11,
                        payload={"action": "stop", "channel": "room"}),
        ])
        db.add_all(
            EventRecord(id=f"{workspace}:{i}", network_id=workspace, type="workspace.agent.control",
                        source="human:system", target="openagents:worker", timestamp=12 + i,
                        payload={"action": "model.set", "sequence": i})
            for i in range(commands_newer_than_stop)
        )
        db.commit()

        history = PostgresStopHistory(EventStore(db, workspace, Service()))
        expected = [{"action": "model.set", "sequence": i}
                    for i in reversed(range(commands_newer_than_stop))]
        if stopped:
            expected.append({"action": "stop", "channel": "room"})
        assert history.commands_after(10, 50) == expected
        assert agent_work_stopped(history, "room") is stopped
