"""Storage and lookup contracts without overlapping database transactions."""

from sqlalchemy.orm import Session

from app.business.file_writes import NewFile
from app.business.issues import IssueAttachmentReader
from app.business.rooms import RoomDraft
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileAccess, PostgresFileRecords
from app.infrastructure.postgres.issues import PostgresIssueAttachments, PostgresIssues
from app.infrastructure.postgres.rooms import PostgresRooms
from app.infrastructure.postgres.routines import PostgresRoutines
from app.infrastructure.postgres.watches import PostgresWatchSubjects, open_watch_scope
from app.models import Channel, FileRecord, Issue, IssueBoard, RoutineRecord, Workspace
from tests.test_scheduler_adapters import FUTURE, NOW, PAST, networks, routine_row  # noqa: F401


OWNER = "owner@example.test"


def test_file_add_stages_distinct_records_with_the_same_name(db, networks):
    """Files.add keeps the caller's Workspace and honours the optional flush."""
    workspace, _ = networks
    drafts = [NewFile(key, "Report.zip", "application/zip", 17, f"object/{key}", f"human:{OWNER}",
                      f"human:{OWNER}", "private", "sales") for key in ("first", "second")]

    with open_read_scope(db, workspace):
        files = PostgresFileRecords()
        staged = files.add(drafts[0], flush=False)
        assert staged in db.new
        saved = files.add(drafts[1], flush=True)
        assert saved not in db.new and db.in_transaction()
        db.commit()

    with Session(db.get_bind()) as reader:
        for draft in drafts:
            row = reader.get(FileRecord, draft.id)
            assert (row.workspace_id, row.filename, row.storage_key, row.visibility, row.channel_name) == (
                workspace, draft.filename, draft.storage_key, draft.visibility, draft.channel_name,
            )
            assert (row.content_type, row.size, row.uploaded_by, row.owner) == (
                draft.content_type, draft.size, draft.uploaded_by, draft.owner,
            )


def test_issue_file_share_facts_distinguish_owner_and_another_reader(db, networks):
    """IssueAttachments.may_share_file applies Files' manage rights to the Issue reader."""
    workspace, _ = networks
    file = FileRecord(id="private-file", workspace_id=workspace, filename="private.txt", size=1,
                      storage_key="private", visibility="private", uploaded_by=f"human:{OWNER}")
    db.add(file)
    db.commit()
    owner = IssueAttachmentReader("human", OWNER, "member")
    other = IssueAttachmentReader("human", "reader@example.test", "member")

    with open_read_scope(db, workspace):
        adapter = PostgresIssueAttachments(PostgresFileRecords(), PostgresFileAccess())
        assert adapter.may_share_file(file, owner) is True
        assert adapter.may_share_file(file, other) is False


def test_issue_spread_updates_only_cards_still_in_the_scoped_lane(db, networks):
    """Issues.spread_lane filters every supplied rank by Workspace, board and status."""
    here, other = networks
    for key in ("current", "another"):
        db.add(IssueBoard(id=key, workspace_id=here, name=key, created_by=f"human:{OWNER}"))
    db.flush()
    cards = [
        Issue(id=key, workspace_id=workspace, board_id=board, status=status, title=key,
              kanban_position=rank, updated_at=NOW, created_by=f"human:{OWNER}")
        for key, workspace, board, status, rank in (
            ("selected", here, "current", "open", 11), ("finished", here, "current", "closed", 22),
            ("different-board", here, "another", "open", 33), ("different-team", other, "current", "open", 44),
        )
    ]
    db.add_all(cards)
    db.commit()

    with open_read_scope(db, here):
        PostgresIssues().spread_lane(cards[0], "open", [(card.id, 1024) for card in cards])
        db.commit()

    with Session(db.get_bind()) as reader:
        saved = [reader.get(Issue, card.id) for card in cards]
        assert [card.kanban_position for card in saved] == [1024, 22, 33, 44]
        assert all(card.updated_at.replace(tzinfo=NOW.tzinfo) == NOW for card in saved)


def test_room_create_stages_an_active_room_in_the_callers_workspace(db, networks):
    """Rooms.create flushes the new room; the caller owns the commit."""
    workspace, _ = networks
    draft = RoomDraft("queue", "Daily queue", True, f"human:{OWNER}", "agent-alpha", None,
                      "public", OWNER, False, None)
    with open_read_scope(db, workspace):
        room = PostgresRooms().create(draft)
        assert room.id and room not in db.new and db.in_transaction()
        db.commit()

    with Session(db.get_bind()) as reader:
        saved = reader.get(Channel, room.id)
        assert (saved.workspace_id, saved.status, saved.name, saved.title, saved.visibility, saved.master_agent) == (
            workspace, "active", "queue", "Daily queue", "public", "agent-alpha",
        )


def test_due_routine_can_be_claimed_once_in_separate_transactions(db, networks):
    """Routines.claim_due advances a due row once and refuses a later claim for the same cutoff."""
    workspace, _ = networks
    db.add_all([routine_row(workspace, "due", next_fires_at=PAST),
                routine_row(workspace, "paused", next_fires_at=PAST, status="paused")])
    db.commit()

    with Session(db.get_bind()) as first, open_read_scope(first, workspace):
        assert PostgresRoutines().claim_due("due", NOW, FUTURE) is True
        first.commit()

    with Session(db.get_bind()) as second, open_read_scope(second, workspace):
        adapter = PostgresRoutines()
        assert adapter.claim_due("due", NOW, FUTURE) is False
        assert adapter.claim_due("paused", NOW, FUTURE) is False
        assert second.get(RoutineRecord, "due").next_fires_at.replace(tzinfo=NOW.tzinfo) == FUTURE
        assert second.get(RoutineRecord, "paused").next_fires_at.replace(tzinfo=NOW.tzinfo) == PAST


def test_routine_cancel_query_returns_the_stored_workspace(db, networks):
    """Routines.for_cancel loads a row by id ahead of its Workspace authorization."""
    here, other = networks
    db.add(routine_row(other, "cancel-me", status="paused"))
    db.commit()

    with open_read_scope(db, here):
        adapter = PostgresRoutines()
        routine = adapter.for_cancel("cancel-me")
        assert (routine.id, routine.workspace, routine.status) == ("cancel-me", other, "paused")
        assert adapter.for_cancel("missing") is None


def test_watch_subjects_workspace_state_retains_the_loaded_workspaces(db, networks):
    """WatchSubjects.workspace_state retains a row for later staging and reports its status."""
    available, deleted = networks
    active_row, deleted_row = (db.get(Workspace, key) for key in networks)
    deleted_row.status = "deleted"
    db.commit()

    with open_watch_scope(db) as scope:
        adapter = PostgresWatchSubjects()
        assert adapter.workspace_state(available) == "available"
        assert adapter.workspace_state(deleted) == "deleted"
        assert adapter.workspace_state("missing") == "missing"
        assert scope.workspaces == {available: active_row, deleted: deleted_row}
