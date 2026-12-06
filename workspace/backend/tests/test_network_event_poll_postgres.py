from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.boundary.network_events import poll_network_events
from app.business.conversations import Poll
from app.models import EventRecord, Workspace
from app.services.access_model import Principal
from app.services.event_store import EventStore, PollMatch, PollScope, PollWindow, Viewer


@pytest.mark.parametrize(("event_type", "expected"), [
    ("workspace.agent.control", ["e-later", "d-equal"]),
    ("workspace.agent", ["g-notice", "e-later", "d-equal"]),
])
def test_network_poll_keeps_legacy_postgres_statements_and_cursor_order(
        postgres_scratch, event_type, expected):
    engine, _ = postgres_scratch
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
