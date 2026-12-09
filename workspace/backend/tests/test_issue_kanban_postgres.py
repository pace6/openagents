"""Run with OPENAGENTS_TEST_POSTGRES_SCRATCH_URL. Only a fresh private schema is used."""
from app.business.issues import IssueFilter, IssueListQuery
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issues import PostgresIssues
from app.models import IssueBoard
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_issue_kanban_adapters import order_workspace, stored_card  # noqa: F401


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
