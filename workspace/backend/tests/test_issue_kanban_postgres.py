"""Run with OPENAGENTS_TEST_POSTGRES_SCRATCH_URL. Only a fresh private schema is used."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.boundary.issues import issue_operations
from app.business.issues import (
    BotIssueChange, CardMove, IssueAuthor, IssueChange, IssueFilter, IssueLaneQuery, IssueListQuery, IssueRejected, IssueViewer,
)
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


def test_board_get_scopes_lookup_and_takes_an_update_lock(db, pg, order_workspace):
    """Boards.get scopes the record and only locks it when requested."""
    other = Workspace(name="Another Workspace")
    db.add(other)
    db.flush()
    db.add_all([
        IssueBoard(id="mine", workspace_id=order_workspace, name="Mine", created_by="human:mia@acme.test"),
        IssueBoard(id="other", workspace_id=other.id, name="Other", created_by="human:mia@acme.test"),
    ])
    db.commit()
    lock = select(IssueBoard.id).where(IssueBoard.id == "mine").with_for_update(nowait=True)
    with open_read_scope(db, order_workspace):
        boards = PostgresIssueBoards()
        assert boards.get("other", lock=True) is None
        assert boards.get("mine").name == "Mine"
        with pg.connect() as writer:
            assert writer.scalar(lock) == "mine"
        assert boards.get("mine", lock=True).name == "Mine"
        with pg.connect() as writer, pytest.raises(OperationalError) as busy:
            writer.execute(lock)
        assert busy.value.orig.pgcode == "55P03"


def test_board_order_lock_is_scoped_to_workspace_and_board(db, pg, order_workspace):
    """Boards.lock_order excludes a concurrent holder of the same board order."""
    with open_read_scope(db, order_workspace):
        PostgresIssueBoards().lock_order("board")
        with Session(pg) as contender, open_read_scope(contender, order_workspace):
            contender.execute(text("SET LOCAL lock_timeout = '200ms'"))
            PostgresIssueBoards().lock_order("other-board")
            with pytest.raises(OperationalError) as busy:
                PostgresIssueBoards().lock_order("board")
            assert busy.value.orig.pgcode == "55P03"
        with Session(pg) as unrelated, open_read_scope(unrelated, "another-workspace"):
            unrelated.execute(text("SET LOCAL lock_timeout = '200ms'"))
            PostgresIssueBoards().lock_order("board")
    db.rollback()
    with Session(pg) as successor, open_read_scope(successor, order_workspace):
        successor.execute(text("SET LOCAL lock_timeout = '200ms'"))
        PostgresIssueBoards().lock_order("board")


def test_board_destination_holds_a_key_share_lock(db, pg, order_workspace):
    """Boards.keep_destination blocks deletion while permitting non-key edits."""
    db.add(IssueBoard(id="destination", workspace_id=order_workspace, name="Shipping", created_by="human:mia@acme.test"))
    db.commit()
    with open_read_scope(db, order_workspace):
        assert PostgresIssueBoards().keep_destination("destination") == "Shipping"
        query = select(IssueBoard.id).where(IssueBoard.id == "destination")
        with pg.connect() as writer:
            assert writer.scalar(query.with_for_update(key_share=True, nowait=True)) == "destination"
            writer.rollback()
            with pytest.raises(OperationalError) as busy:
                writer.execute(query.with_for_update(nowait=True))
            assert busy.value.orig.pgcode == "55P03"
    db.rollback()
    with open_read_scope(db, str(uuid4())):
        assert PostgresIssueBoards().keep_destination("destination") is None


def test_issue_board_cards_lock_only_destination_cards_in_id_order(db, pg, order_workspace):
    """Issues.board_cards returns and locks a board's cards in ID order."""
    other = Workspace(name="Another Workspace")
    db.add_all([other, IssueBoard(id="board", workspace_id=order_workspace, name="Board", created_by="human:mia@acme.test")])
    db.flush()
    z, a, team = [stored_card(order_workspace, key, n) for key, n in (("z", 1), ("a", 2), ("team", 3))]
    foreign = stored_card(other.id, "foreign", 1)
    z.board_id = a.board_id = foreign.board_id = "board"
    db.add_all([z, a, team, foreign])
    db.commit()
    with open_read_scope(db, order_workspace):
        assert [card.id for card in PostgresIssues().board_cards("board")] == ["a", "z"]
        with pg.connect() as writer:
            query = select(Issue.id).with_for_update(nowait=True)
            assert writer.scalar(query.where(Issue.id == "team")) == "team"
            assert writer.scalar(query.where(Issue.id == "foreign")) == "foreign"
        for key in ("a", "z"):
            with pg.connect() as writer, pytest.raises(OperationalError) as busy:
                writer.execute(query.where(Issue.id == key))
            assert busy.value.orig.pgcode == "55P03"


def test_all_board_kanban_reads_rank_legacy_cards_and_put_team_last(db, order_workspace):
    """Issues.find uses PostgreSQL's NULL-last board ordering and rank zero for unnumbered Team cards."""
    db.add(IssueBoard(id="board", workspace_id=order_workspace, name="Board", created_by="human:mia@acme.test"))
    db.flush()
    custom = stored_card(order_workspace, "custom", 2, rank=2)
    custom.board_id = "board"
    db.add_all([
        custom,
        stored_card(order_workspace, "numbered", 1),
        stored_card(order_workspace, "a-zero", None, rank=0),
        stored_card(order_workspace, "legacy", None),
        stored_card(order_workspace, "z-zero", None, rank=0),
        stored_card(order_workspace, "ranked", 3, rank=1),
    ])
    db.flush()
    with open_read_scope(db, order_workspace):
        found = PostgresIssues().find(IssueListQuery(IssueFilter(), 0, 20, kanban=True), None)
    assert [card.id for card in found.issues] == ["custom", "numbered", "a-zero", "legacy", "z-zero", "ranked"]


@pytest.mark.smoke
def test_smoke_issue_move_publishes_issue_topic(client, db, pg, sign_in, monkeypatch):
    """AgentStream still publishes the board refresh from the committed database write."""
    workspace = Workspace(name="Board stream")
    db.add(workspace)
    db.flush()
    ws = str(workspace.id)
    db.add(Issue(id="card", workspace_id=ws, number=1, title="Shipping", created_by="human:mia@issue.test"))
    db.commit()
    headers = sign_in({"id": ws}, "mia")
    wakes = []

    def publish(channel, raw):
        if channel == agent_stream.ui_wake_channel(ws):
            with Session(pg) as reader:
                card = reader.get(Issue, "card")
                wakes.append((json.loads(raw), card.status, card.kanban_position))

    monkeypatch.setattr(agent_stream.cache, "publish_event", publish)

    def version():
        response = client.get("/v1/issues/board-version", headers=headers, params={"network": ws, "board": "team"})
        return response.json()["data"]["version"]

    before = version()
    moved = client.post("/v1/issues/card/move", headers=headers, params={"network": ws},
                        json={"board": "team", "status": "open"})
    assert moved.status_code == 200
    assert before != version()
    assert wakes == [({"topics": ["issues"]}, "open", 1024)]


@pytest.mark.smoke
def test_two_overlapping_moves_preserve_both_insertions(pg, db, order_workspace, monkeypatch):
    """Boards.lock_order and Issues.lane_ranks preserve both committed insertions."""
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


@pytest.mark.smoke
def test_patch_holding_card_can_insert_notification_while_move_waits(pg, db, order_workspace, monkeypatch):
    """Issues.get and Issues.share_workspace_key let a status notification commit before the move."""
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


@pytest.mark.smoke
@pytest.mark.parametrize("leave", ["status", "board"])
def test_rebalance_leaves_the_departing_card_free_to_commit(client, pg, db, sign_in, monkeypatch, leave):
    """Issues.lane_ranks and Issues.spread_lane let a loaded neighbor leave before the spread writes."""
    workspace = Workspace(name="Issue rank race", require_login=True)
    db.add(workspace)
    db.flush()
    network = str(workspace.id)
    headers = sign_in({"id": network}, "mia")
    board = IssueBoard(workspace_id=network, id="elsewhere", name="Other", created_by="human:mia@issue.test")
    db.add(board)
    for number, (key, rank) in enumerate((("left", 0), ("anchor", 1), ("drag", 2)), 1):
        db.add(Issue(id=key, number=number, workspace_id=network, title=key,
                     created_by="human:mia@issue.test", status="open", kanban_position=rank))
    db.commit()
    spread_ready, release_spread = threading.Event(), threading.Event()
    spread = PostgresIssues.spread_lane

    def held_spread(adapter, issue, status, ranks):
        spread_ready.set()
        assert release_spread.wait(8)
        return spread(adapter, issue, status, ranks)

    monkeypatch.setattr(PostgresIssues, "spread_lane", held_spread)

    def post(path, body):
        return client.post(f"/v1/issues/{path}", params={"network": network}, headers=headers, json=body)

    def leave_lane():
        changes = {"status": "closed"} if leave == "status" else {"board_id": "elsewhere"}
        return client.patch("/v1/issues/left", params={"network": network}, headers=headers, json=changes)

    with ThreadPoolExecutor(2) as workers:
        moved = workers.submit(post, "drag/move", {"board": "team", "status": "open", "before": "anchor"})
        try:
            assert spread_ready.wait(5)
            patch = workers.submit(leave_lane)
            answer = patch.result(timeout=5)
            assert answer.status_code == 200, answer.text
            with Session(pg) as stored:
                row = stored.get(Issue, "left")
                assert row.kanban_position is None
                assert (row.board_id, row.status) == (("elsewhere", "open") if leave == "board" else (None, "closed"))
        finally:
            release_spread.set()
        answer = moved.result(timeout=10)
        assert answer.status_code == 200, answer.text
    with Session(pg) as stored:
        assert stored.get(Issue, "left").kanban_position is None
        assert stored.get(Issue, "drag").kanban_position < stored.get(Issue, "anchor").kanban_position


def test_find_pages_each_postgres_team_lane_with_its_own_cursor(db, pg, order_workspace):
    """Issues.find pages the PostgreSQL NULL-board lane window and excludes other boards."""
    name = "other-board"
    db.add(IssueBoard(id=name, workspace_id=order_workspace, name=name, created_by="human:mia@acme.test"))
    db.flush()
    for number in range(1, 251):
        card = stored_card(order_workspace, f"card-{number}", number, rank=100 if number == 5 else None)
        if number > 50:
            card.status = "closed"
        db.add(card)
    competitor = stored_card(order_workspace, "custom-closed", 251)
    competitor.status = "closed"
    competitor.board_id = name
    db.add(competitor)
    db.commit()
    filters = IssueFilter(board="team")
    with open_read_scope(db, order_workspace):
        adapter = PostgresIssues()
        first = adapter.find(IssueLaneQuery(filters, 0, 100), None)
        second = adapter.find(IssueLaneQuery(filters, first.next_offset, 100), None)
    opened = [row.id for row in first.issues if row.status == "open"]
    assert len(opened) == 50 and opened[-1] == "card-5"
    assert (first.next_offset, first.next_in_column) == (100, {"closed": "card-150"})
    assert (second.next_offset, second.next_in_column, second.issues[0].id) == (None, {}, "card-150")
    assert {row.id for row in first.issues + second.issues} == {f"card-{n}" for n in range(1, 251)}


@pytest.mark.smoke
@pytest.mark.parametrize("bot", [False, True], ids=["web", "bot"])
@pytest.mark.parametrize("delete_first", [False, True], ids=["move-first", "delete-first"])
def test_delete_racing_move_into_board(pg, db, order_workspace, monkeypatch, bot, delete_first):
    """Boards.lock_order and Issues.board_cards keep a board delete atomic against both move entries."""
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
