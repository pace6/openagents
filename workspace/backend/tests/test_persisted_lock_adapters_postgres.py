"""Inspect row and advisory locks in the transaction that acquired them."""

import pytest
from sqlalchemy import text

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileRecords
from app.infrastructure.postgres.issues import PostgresIssueBoards, PostgresIssues
from app.infrastructure.postgres.routines import PostgresRoutines
from app.models import FileRecord, Issue, IssueBoard, RoutineRecord, Workspace
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_scheduler_adapters import networks, routine_row  # noqa: F401


@pytest.fixture
def boards(db, networks):
    here, other = networks
    for key, workspace in (("sales", here), ("support", here), ("foreign-board", other)):
        db.add(IssueBoard(id=key, workspace_id=workspace, name=key.title(), created_by="human:owner@example.test"))
    db.commit()


def seed_issues(db, networks):
    here, other = networks
    for key, workspace, board, number in (
        ("card-z", here, "sales", 17), ("card-a", here, "sales", 4), ("off-board", here, "support", 20),
        ("foreign-card", other, "foreign-board", 99),
    ):
        db.add(Issue(id=key, workspace_id=workspace, board_id=board, number=number, title=key,
                     created_by="human:owner@example.test"))
    db.commit()


def locked_here(db, model, key):
    # A single locking transaction leaves its own xid in the tuple header.
    table = model.__table__.name
    return db.scalar(text(f"SELECT xmax = pg_current_xact_id()::xid FROM {table} WHERE id = :id"), {"id": key})


def test_board_get_scopes_the_id_and_locks_only_on_request(db, networks, boards):
    """Boards.get reads within the Workspace and acquires an optional row lock."""
    with open_read_scope(db, networks[0]):
        adapter = PostgresIssueBoards()
        assert adapter.get("sales").id == "sales"
        assert not locked_here(db, IssueBoard, "sales")
        assert adapter.get("sales", lock=True).id == "sales"
        assert adapter.get("foreign-board", lock=True) is None
        assert locked_here(db, IssueBoard, "sales")
        assert not locked_here(db, IssueBoard, "foreign-board")


def test_keep_destination_holds_the_selected_boards_row(db, networks, boards):
    """Boards.keep_destination locks and returns the name of the scoped destination."""
    with open_read_scope(db, networks[0]):
        adapter = PostgresIssueBoards()
        assert adapter.keep_destination("foreign-board") is None
        assert adapter.keep_destination("support") == "Support"
        assert locked_here(db, IssueBoard, "support")
        assert not locked_here(db, IssueBoard, "foreign-board")


def test_lock_order_holds_the_scoped_advisory_key_until_commit(db, networks):
    """Boards.lock_order takes the PostgreSQL transaction lock for that Workspace and board."""
    here, _ = networks
    held = text("""
        SELECT EXISTS (
            SELECT FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory'
            AND granted AND mode = 'ExclusiveLock' AND objsubid = 1
            AND ((classid::bigint << 32) | objid::bigint) = hashtextextended(:key, 0)
        )
    """)
    key = {"key": f"issue-kanban/{here}/sales"}
    with open_read_scope(db, here):
        assert db.scalar(held, key) is False
        PostgresIssueBoards().lock_order("sales")
        assert db.scalar(held, key) is True
        db.commit()
    assert db.scalar(held, key) is False


def test_issue_get_resolves_scoped_ids_and_numbers_with_optional_lock(db, networks, boards):
    """Issues.get accepts numeric and opaque keys and can lock the found row."""
    seed_issues(db, networks)
    with open_read_scope(db, networks[0]):
        adapter = PostgresIssues()
        assert adapter.get(17).id == adapter.get("17").id == "card-z"
        assert not locked_here(db, Issue, "card-z")
        assert adapter.get("card-z", lock=True).id == "card-z"
        assert adapter.get(99, lock=True) is None
        assert locked_here(db, Issue, "card-z")
        assert not locked_here(db, Issue, "foreign-card")


def test_board_cards_locks_only_the_requested_set_and_orders_by_id(db, networks, boards):
    """Issues.board_cards locks the scoped board's cards in id order."""
    seed_issues(db, networks)
    with open_read_scope(db, networks[0]):
        cards = PostgresIssues().board_cards("sales")
        assert [card.id for card in cards] == ["card-a", "card-z"]
        assert all(locked_here(db, Issue, card.id) for card in cards)
        assert not locked_here(db, Issue, "off-board")
        assert [card.id for card in PostgresIssues().board_cards("foreign-board")] == []


def test_highest_issue_number_locks_its_workspace_and_returns_its_maximum(db, networks, boards):
    """Issues.highest_number locks the Workspace and ignores numbers outside it."""
    seed_issues(db, networks)
    here, other = networks

    with open_read_scope(db, here):
        assert PostgresIssues().highest_number() == 20
        assert locked_here(db, Workspace, here)
        assert not locked_here(db, Workspace, other)


def test_share_workspace_key_locks_only_the_scoped_workspace(db, networks):
    """Issues.share_workspace_key holds the scoped Workspace row in PostgreSQL."""
    here, other = networks

    with open_read_scope(db, here):
        PostgresIssues().share_workspace_key()
        assert locked_here(db, Workspace, here)
        assert not locked_here(db, Workspace, other)


def test_file_lock_holds_the_record_named_by_id(db, networks):
    """Files.lock reads and locks the specified file, even without a scoped Workspace."""
    db.add_all([
        FileRecord(id=key, workspace_id=networks[0], filename=f"{key}.txt", size=5, storage_key=key,
                   uploaded_by="human:owner@example.test")
        for key in ("target", "another-file")
    ])
    db.commit()

    with open_read_scope(db, None):
        adapter = PostgresFileRecords()
        assert adapter.lock("target").filename == "target.txt"
        assert adapter.lock("missing") is None
        assert locked_here(db, FileRecord, "target")
        assert not locked_here(db, FileRecord, "another-file")


def test_lock_for_run_reads_and_locks_only_the_scoped_routine(db, networks):
    """Routines.lock_for_run locks a Routine row inside its Workspace."""
    here, other = networks
    db.add_all([routine_row(here, "mine"), routine_row(other, "elsewhere")])
    db.commit()

    with open_read_scope(db, here):
        adapter = PostgresRoutines()
        assert adapter.lock_for_run("mine").id == "mine"
        assert adapter.lock_for_run("elsewhere") is None
        assert locked_here(db, RoutineRecord, "mine")
        assert not locked_here(db, RoutineRecord, "elsewhere")
