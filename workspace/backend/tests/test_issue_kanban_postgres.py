"""Run with OPENAGENTS_TEST_POSTGRES_SCRATCH_URL. Only a fresh private schema is used."""
import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Issue, NotificationRecord, Workspace
from app.routers import issues
from app.services import agent_stream, bot_issues
from tests import conftest
from tests.test_issue_boards import make_board, make_issue, url
from tests.test_issue_kanban import move
from tests.test_visibility import _bearer, no_push, people  # noqa: F401


@pytest.fixture(scope="module")
def scratch():
    uri = os.getenv("OPENAGENTS_TEST_POSTGRES_SCRATCH_URL")
    if not uri:
        pytest.skip("set OPENAGENTS_TEST_POSTGRES_SCRATCH_URL to run PostgreSQL checks")
    schema = "kanban_test_" + uuid.uuid4().hex
    admin = create_engine(uri)
    assert admin.dialect.name == "postgresql"
    engine = create_engine(uri, connect_args={"options": f"-csearch_path={schema} -cstatement_timeout=10000"})
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        Base.metadata.create_all(engine, checkfirst=False)
        yield engine, schema
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


@pytest.fixture(autouse=True)
def pg(scratch, monkeypatch):
    engine, schema = scratch
    monkeypatch.setattr(conftest, "TestingSessionLocal", sessionmaker(bind=engine, autoflush=False))
    yield engine
    # Every table is qualified with this suite's random schema. TRUNCATE
    # without CASCADE cannot follow a reference into another schema.
    tables = ", ".join(f'"{schema}"."{t.name}"' for t in Base.metadata.tables.values())
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables}"))


def test_pages_rank_each_lane_independently_and_move_wakes_readers(client, db, workspace, people, monkeypatch):
    ws = workspace["id"]
    db.add_all([Issue(id=f"card-{n}", workspace_id=ws, number=n, title=str(n), created_by="human:mia@acme.test",
                      status="open" if n <= 50 else "closed") for n in range(1, 251)])
    db.commit()
    wakes = []
    monkeypatch.setattr(agent_stream.cache, "publish_event", lambda channel, raw: wakes.append((channel, json.loads(raw))))
    def version():
        return client.get(url(workspace, "/board-version") + "&board=team", headers=_bearer("mia", workspace)).json()["data"]["version"]
    before = version()
    assert move(client, workspace, "card-5", "open").status_code == 200
    assert before != version()
    assert (agent_stream.ui_wake_channel(ws), {"topics": ["issues"]}) in wakes
    def page(offset):
        return client.get(url(workspace) + f"&kanban=true&per_column=true&board=team&offset={offset}",
                          headers=_bearer("mia", workspace)).json()["data"]
    first, second = page(0), page(100)
    assert client.get(url(workspace) + "&kanban=true&per_column=true", headers=_bearer("mia", workspace)).status_code == 422
    opened = [i["id"] for i in first["issues"] if i["status"] == "open"]
    assert len(opened) == 50 and opened[-1] == "card-5"
    assert first["next_offset"] == 100 and first["next_in_column"] == {"closed": "card-150"}
    assert second["next_offset"] is None and second["issues"][0]["id"] == "card-150"
    assert len(set(i["id"] for i in first["issues"] + second["issues"])) == 250


def test_board_change_and_delete_clear_stored_positions(client, db, workspace, people):
    board = make_board(client, workspace, "Sales").json()["data"]["id"]
    card = make_issue(client, workspace, "Estimate")["id"]
    def rank():
        return db.scalar(select(Issue.kanban_position).where(Issue.id == card))
    assert move(client, workspace, card, "open").is_success and rank() is not None
    assert client.patch(url(workspace, f"/{card}"), json={"board_id": board}, headers=_bearer("mia", workspace)).is_success
    assert rank() is None
    assert move(client, workspace, card, "open", board=board).is_success and rank() is not None
    assert client.delete(url(workspace, f"/boards/{board}"), headers=_bearer("mia", workspace)).is_success
    assert rank() is None and db.scalar(select(Issue.board_id).where(Issue.id == card)) is None


def test_two_overlapping_moves_preserve_both_insertions(client, db, workspace, people, monkeypatch):
    a, b, anchor = [make_issue(client, workspace, n)["id"] for n in "ABC"]
    held, contender = threading.Event(), threading.Event()
    original = issues._lock_card_order
    def lock(*args):
        if held.is_set():
            contender.set()
            return original(*args)
        original(*args)
        held.set()
        assert contender.wait(5)
    monkeypatch.setattr(issues, "_lock_card_order", lock)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(move, client, workspace, a, "open", anchor)
        assert held.wait(5)
        second = pool.submit(move, client, workspace, b, "open", anchor)
        assert first.result().is_success and second.result().is_success
    rows = db.execute(select(Issue.id, issues._card_position()).where(Issue.workspace_id == workspace["id"])
                      .order_by(issues._card_position())).all()
    assert [r.id for r in rows] == [a, b, anchor]
    assert len(set(r[1] for r in rows)) == 3


def test_patch_holding_card_can_insert_notification_while_move_waits(client, db, workspace, people, monkeypatch):
    card = make_issue(client, workspace, "X")["id"]
    held, mover = threading.Event(), threading.Event()
    original = issues._issue
    def locked(*args, **kwargs):
        if kwargs.get("lock") and held.is_set():
            mover.set()
        row = original(*args, **kwargs)
        if kwargs.get("lock") and not held.is_set():
            held.set()
            assert mover.wait(5)
        return row
    monkeypatch.setattr(issues, "_issue", locked)
    with ThreadPoolExecutor(2) as pool:
        patch = pool.submit(client.patch, url(workspace, f"/{card}"), headers=_bearer("adam", workspace),
                            json={"status": "paused"})
        assert held.wait(5)
        drag = pool.submit(move, client, workspace, card, "closed")
        assert patch.result().is_success and drag.result().is_success
    assert db.scalar(select(Issue.status).where(Issue.id == card)) == "closed"
    assert db.scalar(select(NotificationRecord.id).where(NotificationRecord.recipient_email == "mia@acme.test"))


@pytest.mark.parametrize("leave", ["status", "board"])
def test_spread_does_not_write_rank_to_a_departed_card(pg, client, db, workspace, people, leave):
    other = make_board(client, workspace, "Other").json()["data"]["id"]
    left, anchor, drag = [make_issue(client, workspace, n)["id"] for n in "ABC"]
    db.get(Issue, left).kanban_position = 0
    db.get(Issue, anchor).kanban_position = 1
    db.commit()
    ready, resume = threading.Event(), threading.Event()
    def before_sql(conn, cursor, statement, params, context, many):
        if many and statement.startswith("UPDATE issues SET") and "kanban_position" in statement:
            ready.set()
            assert resume.wait(5)
    event.listen(pg, "before_cursor_execute", before_sql)
    try:
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(move, client, workspace, drag, "open", anchor)
            try:
                assert ready.wait(5)
                patch = {"status": "closed"} if leave == "status" else {"board_id": other}
                assert client.patch(url(workspace, f"/{left}"), headers=_bearer("mia", workspace), json=patch).is_success
            finally:
                resume.set()
            assert future.result().is_success
        assert db.scalar(select(Issue.kanban_position).where(Issue.id == left)) is None
    finally:
        event.remove(pg, "before_cursor_execute", before_sql)


def test_bot_board_and_status_changes_reset_rank(client, workspace, db, people):
    target = make_board(client, workspace, "Sales").json()["data"]["id"]
    card = make_issue(client, workspace, "Call back")
    for board, args, expected in [
        ("team", {"board": "Sales"}, (target, "open")),
        (target, {"status": "closed"}, (target, "closed")),
        (target, {"board": "Team issues"}, (None, "closed")),
    ]:
        assert move(client, workspace, card["id"], db.get(Issue, card["id"]).status, board=board).is_success
        db.expire_all()
        assert db.get(Issue, card["id"]).kanban_position is not None
        result = bot_issues.update_issue(db, workspace["id"], "agent-alpha", {"number": card["number"], **args})
        assert not result["isError"], result
        row = db.get(Issue, card["id"])
        assert (row.board_id, row.status, row.kanban_position) == (*expected, None)


def test_start_and_continue_issue_work_clear_rank(client, db, workspace, people, monkeypatch):
    from unittest.mock import AsyncMock
    from tests.test_issues import request_work
    from app.services import cloud_agent
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", AsyncMock())
    card = make_issue(client, workspace, "Follow up")
    started = None
    for _ in range(2):
        assert move(client, workspace, card["id"], "open").is_success
        assert db.scalar(select(Issue.kanban_position).where(Issue.id == card["id"])) is not None
        result = request_work(client, workspace, card).json()["data"]
        assert result.get("channel_name"), result
        if started:
            assert result["channel_name"] == started
        started = result["channel_name"]
        assert db.execute(select(Issue.status, Issue.kanban_position).where(Issue.id == card["id"])).one() == ("in_progress", None)


@pytest.mark.parametrize("bot", [False, True], ids=["web", "bot"])
@pytest.mark.parametrize("delete_first", [False, True], ids=["move-first", "delete-first"])
def test_delete_racing_move_into_board(client, pg, db, workspace, people, monkeypatch, bot, delete_first):
    target = make_board(client, workspace, "Sales").json()["data"]["id"]
    card = make_issue(client, workspace, "Lead")
    assert move(client, workspace, card["id"], "open").is_success
    held, contender = threading.Event(), threading.Event()
    original = issues._lock_card_order
    def lock(*args):
        assert args[-1] == target
        if held.is_set():
            contender.set()
            return original(*args)
        original(*args)
        held.set()
        assert contender.wait(5)
    monkeypatch.setattr(issues, "_lock_card_order", lock)
    def change_board():
        if bot:
            with sessionmaker(bind=pg)() as session:
                answer = bot_issues.update_issue(session, workspace["id"], "agent-alpha", {"number": card["number"], "board": "Sales"})
                if delete_first:
                    assert answer["isError"] and "deleted" in answer["content"][0]["text"]
                else:
                    assert not answer["isError"]
        else:
            response = client.patch(url(workspace, f"/{card['id']}"), json={"board_id":target}, headers=_bearer("mia", workspace))
            assert response.status_code == (404 if delete_first else 200)
    def delete():
        assert client.delete(url(workspace, f"/boards/{target}"), headers=_bearer("mia", workspace)).is_success
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(delete if delete_first else change_board)
        assert held.wait(5)
        b = pool.submit(change_board if delete_first else delete)
        a.result()
        b.result()
    row = db.get(Issue, card["id"])
    assert row.board_id is None
    assert (row.kanban_position is not None) == delete_first


def test_rolling_move_conflicts_with_v52_lock_but_allows_fk_reads(client, pg, workspace, people, monkeypatch):
    from sqlalchemy.exc import OperationalError
    card = make_issue(client, workspace, "Swap")
    original = issues._lock_card_order
    def inspect_lock(*args):
        q = select(Workspace.id).where(Workspace.id == workspace["id"])
        with pg.connect() as conn:
            conn.execute(q.with_for_update(read=True, key_share=True, nowait=True))
            conn.rollback()
            with pytest.raises(OperationalError) as caught:
                conn.execute(q.with_for_update(nowait=True))
            assert getattr(caught.value.orig, "pgcode", None) == "55P03" or getattr(caught.value.orig, "sqlstate", None) == "55P03"
        return original(*args)
    monkeypatch.setattr(issues, "_lock_card_order", inspect_lock)
    assert move(client, workspace, card["id"], "open").is_success
