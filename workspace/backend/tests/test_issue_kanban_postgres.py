"""Run with OPENAGENTS_TEST_POSTGRES_SCRATCH_URL. Only a fresh private schema is used."""
import json

import pytest
from sqlalchemy.orm import Session

from app.business.issues import IssueFilter, IssueLaneQuery, IssueListQuery
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issues import PostgresIssues
from app.models import Issue, IssueBoard, Workspace
from app.services import agent_stream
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


def test_save_a_rank_only_move_updates_the_version_and_wakes_readers(db, pg, order_workspace, monkeypatch):
    """Issues.save persists the timestamp and publishes the issues topic for a same-lane move."""
    card = stored_card(order_workspace, "card-5", 5)
    db.add(card)
    db.commit()
    before = card.updated_at
    wakes = []

    def publish(channel, raw):
        if channel == agent_stream.ui_wake_channel(order_workspace):
            with Session(pg) as reader:
                saved = reader.get(Issue, "card-5")
                wakes.append((json.loads(raw), saved.status, saved.kanban_position))

    monkeypatch.setattr(agent_stream.cache, "publish_event", publish)

    with open_read_scope(db, order_workspace):
        card.kanban_position = 0
        PostgresIssues().save(card)
        db.commit()

    with Session(pg) as reader:
        saved = reader.get(Issue, "card-5")
        assert saved.kanban_position is not None
        assert saved.updated_at != before
    assert wakes == [({"topics": ["issues"]}, "open", 0)]


def test_save_persists_the_cleared_board_and_rank(db, pg, order_workspace):
    """Issues.save persists the board and rank cleared when a card goes back to Team issues."""
    board = IssueBoard(id="sales", workspace_id=order_workspace, name="Sales", created_by="human:mia@acme.test")
    db.add(board)
    db.flush()
    card = stored_card(order_workspace, "estimate", 1, rank=1024)
    card.title, card.board_id = "Estimate", board.id
    db.add(card)
    db.commit()

    with open_read_scope(db, order_workspace):
        card.board_id = card.kanban_position = None
        PostgresIssues().save(card)
        db.commit()

    with Session(pg) as reader:
        saved = reader.get(Issue, "estimate")
        assert (saved.board_id, saved.kanban_position) == (None, None)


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
