"""Run with OPENAGENTS_TEST_POSTGRES_SCRATCH_URL. Only a fresh private schema is used."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.boundary.issues import issue_operations
from app.business.issues import BotIssueChange, CardMove, IssueAuthor, IssueChange, IssueFilter, IssueLaneQuery, IssueRejected, IssueViewer
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issues import PostgresIssueBoards, PostgresIssues, card_position
from app.models import Issue, IssueBoard, NotificationRecord, User, Workspace, WorkspaceMembership
from app.services import agent_stream
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401


@pytest.fixture
def order_workspace(db):
    workspace = Workspace(name="Issue mutations")
    db.add(workspace)
    db.flush()
    return str(workspace.id)


def stored_card(workspace_id, key, number, *, rank=None):
    return Issue(id=key, number=number, workspace_id=workspace_id, title=key,
                 created_by="human:mia@acme.test", status="open", kanban_position=rank)


def test_ranked_cards_use_lanes_fallback_ranks_and_offsets(db):
    """Issues.find pages each lane by rank and falls back to the issue number."""
    workspace = Workspace(name="Issue ranks")
    db.add(workspace)
    db.flush()
    ws = workspace.id
    db.add_all([Issue(id=f"card-{n}", workspace_id=ws, number=n, title=str(n), created_by="human:mia@acme.test",
                      status="open" if n <= 50 else "closed", kanban_position=1 if n == 5 else None)
                for n in range(1, 251)])
    db.flush()
    with open_read_scope(db, ws):
        issues = PostgresIssues()
        first = issues.find(IssueLaneQuery(IssueFilter(board="team"), 0, 100), None)
        second = issues.find(IssueLaneQuery(IssueFilter(board="team"), 100, 100), None)
    opened = [i.id for i in first.issues if i.status == "open"]
    assert len(opened) == 50 and opened[0] == "card-50" and opened[-1] == "card-5"
    assert first.next_offset == 100 and first.next_in_column == {"closed": "card-150"}
    assert second.next_offset is None and second.issues[0].id == "card-150"
    assert len({i.id for i in first.issues + second.issues}) == 250


@pytest.mark.smoke
def test_smoke_issue_move_publishes_issue_topic(client, db, sign_in, monkeypatch):
    """AgentStream still publishes the board refresh from the committed database write."""
    workspace = Workspace(name="Board stream")
    db.add(workspace)
    db.flush()
    ws = str(workspace.id)
    db.add(Issue(id="card", workspace_id=ws, number=1, title="Shipping", created_by="human:mia@issue.test"))
    db.commit()
    headers = sign_in({"id": ws}, "mia")
    wakes = []
    monkeypatch.setattr(agent_stream.cache, "publish_event", lambda channel, raw: wakes.append((channel, json.loads(raw))))

    def version():
        response = client.get("/v1/issues/board-version", headers=headers, params={"network": ws, "board": "team"})
        return response.json()["data"]["version"]

    before = version()
    moved = client.post("/v1/issues/card/move", headers=headers, params={"network": ws}, json={"board": "team", "status": "open"})
    assert moved.status_code == 200
    assert before != version()
    assert (agent_stream.ui_wake_channel(ws), {"topics": ["issues"]}) in wakes


def test_two_overlapping_moves_preserve_both_insertions(pg, db, order_workspace, monkeypatch):
    """Boards.lock_order serializes moves in the same board before either assigns a rank."""
    a, b, anchor = "A", "B", "C"
    db.add_all([stored_card(order_workspace, key, number) for number, key in enumerate((a, b, anchor), 1)])
    db.commit()
    held, contender = threading.Event(), threading.Event()
    original = PostgresIssueBoards.lock_order

    def lock(*args):
        if held.is_set():
            contender.set()
            return original(*args)
        original(*args)
        held.set()
        assert contender.wait(5)

    def drag(card):
        with Session(pg) as session, issue_operations(session, order_workspace) as operations:
            operations.move_card(card, IssueAuthor("human:mia@acme.test", "Mia"), CardMove("team", "open", anchor))

    monkeypatch.setattr(PostgresIssueBoards, "lock_order", lock)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(drag, a)
        assert held.wait(5)
        second = pool.submit(drag, b)
        first.result(timeout=10)
        second.result(timeout=10)
    rows = db.execute(select(Issue.id, card_position()).where(Issue.workspace_id == order_workspace)
                      .order_by(card_position())).all()
    assert [r.id for r in rows] == [a, b, anchor]
    assert len(set(r[1] for r in rows)) == 3


def test_patch_holding_card_can_insert_notification_while_move_waits(pg, db, order_workspace, monkeypatch):
    """Issues.get locks the card while concurrent key shares permit the notification insert."""
    card = "X"
    owner = User(email="mia@acme.test", display_name="Mia")
    db.add(owner)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=order_workspace, user_id=owner.id, role="member"))
    db.add(stored_card(order_workspace, card, 1))
    db.commit()
    held, mover = threading.Event(), threading.Event()
    original = PostgresIssues.get

    def locked(*args, **kwargs):
        if kwargs.get("lock") and held.is_set():
            mover.set()
        row = original(*args, **kwargs)
        if kwargs.get("lock") and not held.is_set():
            held.set()
            assert mover.wait(5)
        return row

    def edit():
        with Session(pg) as session, issue_operations(session, order_workspace) as operations:
            operations.update_issue(card, IssueAuthor("human:adam@acme.test", "Adam"), IssueViewer("adam@acme.test", True),
                                    IssueChange(frozenset({"status"}), status="paused"), None)

    def drag():
        with Session(pg) as session, issue_operations(session, order_workspace) as operations:
            operations.move_card(card, IssueAuthor("human:mia@acme.test", "Mia"), CardMove("team", "closed", None))

    monkeypatch.setattr(PostgresIssues, "get", locked)
    with ThreadPoolExecutor(2) as pool:
        patch = pool.submit(edit)
        assert held.wait(5)
        moved = pool.submit(drag)
        patch.result(timeout=10)
        moved.result(timeout=10)
    assert db.scalar(select(Issue.status).where(Issue.id == card)) == "closed"
    assert db.scalar(select(NotificationRecord.id).where(NotificationRecord.recipient_email == "mia@acme.test"))


@pytest.mark.parametrize("leave", ["status", "board"])
def test_spread_does_not_write_rank_to_a_departed_card(pg, db, leave):
    """Issues.spread_lane ignores cards that committed a board or status change."""
    workspace = Workspace(name="Issue rank changes")
    db.add(workspace)
    db.flush()
    workspace_id = str(workspace.id)
    other = IssueBoard(workspace_id=workspace_id, id="other", name="Other", created_by="human:mia@acme.test")
    db.add(other)
    db.add_all([stored_card(workspace_id, key, rank + 1, rank=rank)
                for rank, key in enumerate(("left", "anchor", "drag"))])
    db.commit()
    drag = db.get(Issue, "drag")
    with Session(pg) as competitor:
        departing = competitor.get(Issue, "left")
        if leave == "status":
            departing.status = "closed"
        else:
            departing.board_id = "other"
        departing.kanban_position = None
        competitor.commit()
    with open_read_scope(db, workspace_id):
        PostgresIssues().spread_lane(drag, "open", [("left", 1024), ("anchor", 2048)])
        db.commit()
    with Session(pg) as saved:
        assert saved.get(Issue, "left").kanban_position is None
        assert saved.get(Issue, "anchor").kanban_position == 2048


@pytest.mark.parametrize("bot", [False, True], ids=["web", "bot"])
@pytest.mark.parametrize("delete_first", [False, True], ids=["move-first", "delete-first"])
def test_delete_racing_move_into_board(pg, db, order_workspace, monkeypatch, bot, delete_first):
    """Boards.lock_order serializes deletion against both bot and person board moves."""
    target = "sales"
    db.add(IssueBoard(id=target, workspace_id=order_workspace, name="Sales", created_by="human:mia@acme.test"))
    db.add(stored_card(order_workspace, "lead", 1, rank=1024))
    db.commit()
    author = IssueAuthor("human:mia@acme.test", "Mia")
    viewer = IssueViewer("mia@acme.test")
    held, contender = threading.Event(), threading.Event()
    original = PostgresIssueBoards.lock_order

    def lock(*args):
        assert args[-1] == target
        if held.is_set():
            contender.set()
            return original(*args)
        original(*args)
        held.set()
        assert contender.wait(5)

    monkeypatch.setattr(PostgresIssueBoards, "lock_order", lock)

    def change_board():
        with Session(pg) as session, issue_operations(session, order_workspace) as operations:
            def change():
                if bot:
                    return operations.bot_update_issue("agent-alpha", author.source, 1, BotIssueChange("", "", "", "Sales", "", False))
                return operations.update_issue("lead", author, viewer, IssueChange(frozenset({"board_id"}), board_id=target), None)

            if delete_first:
                with pytest.raises(IssueRejected, match="deleted" if bot else "Issue board not found") as refusal:
                    change()
                assert refusal.value.reason == "missing"
            else:
                change()

    def delete():
        with Session(pg) as session, issue_operations(session, order_workspace) as operations:
            assert operations.delete_board(viewer, target) == (0 if delete_first else 1)

    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(delete if delete_first else change_board)
        assert held.wait(5)
        b = pool.submit(change_board if delete_first else delete)
        a.result(timeout=10)
        b.result(timeout=10)
    row = db.get(Issue, "lead")
    assert row.board_id is None
    assert (row.kanban_position is not None) == delete_first


def test_workspace_key_share_conflicts_with_v52_lock_but_allows_fk_reads(db, pg):
    """Issues.share_workspace_key blocks a workspace update and permits another key share."""
    from sqlalchemy.exc import OperationalError

    workspace = Workspace(name="Issue ordering lock")
    db.add(workspace)
    db.flush()
    workspace_id = str(workspace.id)
    db.commit()
    with open_read_scope(db, workspace_id):
        PostgresIssues().share_workspace_key()
        q = select(Workspace.id).where(Workspace.id == workspace_id)
        with pg.connect() as conn:
            conn.execute(q.with_for_update(read=True, key_share=True, nowait=True))
            conn.rollback()
            with pytest.raises(OperationalError) as caught:
                conn.execute(q.with_for_update(nowait=True))
            assert getattr(caught.value.orig, "pgcode", None) == "55P03" or getattr(caught.value.orig, "sqlstate", None) == "55P03"
