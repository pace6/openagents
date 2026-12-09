"""Approval and Sharing race behavior at driven adapters."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.infrastructure.postgres.agent_sharing import PostgresSharingMemberships
from app.infrastructure.postgres.approvals import PostgresApprovalAccess, PostgresApprovals
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, open_read_scope
from app.models import ApprovalRequest, Channel, ChannelAgentSharing, Workspace, WorkspaceMember
from tests.postgres_helpers import pg  # noqa: F401


def test_room_sharing_setting_reads_the_concurrent_value_after_its_commit(db, pg):
    """SharingMemberships.set_room_sharing returns the committed row for readback."""
    workspace = Workspace(name="Sharing")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    room = Channel(workspace_id=wid, name="sharing-readback", visibility="private")
    db.add(room)
    db.flush()
    room_id = room.id
    db.commit()
    owner = "sharing-owner@issue.test"
    memberships = PostgresSharingMemberships()

    with open_read_scope(db, wid):
        first = memberships.set_room_sharing(room, owner, "no")
        db.commit()
        assert (first.enabled, first.mode) == (False, "no")
        first = memberships.set_room_sharing(room, owner, "yes")
        db.commit()

        with Session(pg) as second, open_read_scope(second, wid):
            assert second.get(ChannelAgentSharing, (room_id, owner)).mode == "yes"
            second_room = second.get(Channel, room_id)
            follow_up = memberships.set_room_sharing(second_room, owner, "approval")
            second.commit()
            assert (follow_up.enabled, follow_up.mode) == (False, "approval")

        assert (first.enabled, first.mode) == (False, "approval")


def test_approval_lock_waits_for_writer_and_reads_the_committed_decision(db, pg):
    """Approvals.lock blocks on the same approval then reads the winner's committed status."""
    workspace = Workspace(name="Approval")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    db.add(ApprovalRequest(id="approval", workspace_id=wid, channel_name="general",
                           requested_by="agent-alpha", kind="public_share_request", action="Create a public link",
                           status="pending"))
    db.commit()
    locked = Event()
    started = Event()
    sessions = {}
    approvals = PostgresApprovals()

    def second_decision():
        with Session(pg) as second, open_read_scope(second, wid):
            sessions["second"] = second.scalar(text("SELECT pg_backend_pid()"))
            started.set()
            record = approvals.lock(wid, "approval")
            locked.set()
            return record.status, record.resolution_event_id

    with ThreadPoolExecutor(max_workers=1) as worker, Session(pg) as first, open_read_scope(first, wid):
        result = approvals.lock(wid, "approval")
        first_pid = first.scalar(text("SELECT pg_backend_pid()"))
        future = worker.submit(second_decision)
        try:
            assert started.wait(4)
            with Session(pg) as observer:
                deadline = monotonic() + 4
                while first_pid not in observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": sessions["second"]}):
                    assert not locked.is_set() and monotonic() < deadline, "Second decision did not wait on the approval row"
                    sleep(0.02)
                assert observer.get(ApprovalRequest, "approval").status == "pending"
            result.status = "approved"
            result.resolution_event_id = "message"
            first.commit()
        finally:
            first.rollback()
        assert future.result(timeout=4) == ("approved", "message")

def test_approval_write_saves_status_and_resolution_reference_together(db, pg):
    """ApprovalStaging.update stores the terminal status and the linked resolution event."""
    workspace = Workspace(name="Approval")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    approval = ApprovalRequest(id="approval", workspace_id=wid, channel_name="general",
                               requested_by="agent-alpha", kind="public_share_request", action="Create a public link",
                               status="pending")
    db.add(approval)
    db.commit()

    with open_read_scope(db, wid):
        PostgresApprovals().update(approval, {"status": "approved", "resolution_event_id": "message"})
        assert inspect(approval).attrs.status.history.has_changes()
        db.commit()

    with Session(pg) as reader:
        saved = reader.get(ApprovalRequest, "approval")
        assert saved.status == "approved" and saved.resolution_event_id == "message"


def test_failed_public_link_approval_rolls_back_the_saved_decision(db, pg):
    """UnitOfWork.rollback discards the flushed Approval decision fields."""
    workspace = Workspace(name="Approval")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    approval = ApprovalRequest(id="approval", workspace_id=wid, channel_name="general",
                               requested_by="agent-alpha", kind="public_share_request",
                               action="Create a public link", status="pending")
    db.add(approval)
    db.commit()
    with open_read_scope(db, wid):
        work = PostgresUnitOfWork(lambda effect: None)
        work.open()
        approval.status = "approved"
        approval.resolved_by = "file-owner@issue.test"
        approval.resolution_event_id = "message"
        db.flush()
        work.rollback()

    with Session(pg) as reader:
        saved = reader.get(ApprovalRequest, "approval")
        assert (saved.status, saved.resolved_by, saved.resolution_event_id) == ("pending", None, None)


def test_read_approval_owner_observes_the_committed_owner_change(db, pg):
    """ApprovalAccess.agent_owner reads a committed owner update after an earlier read."""
    workspace = Workspace(name="Approval owner")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    db.add(WorkspaceMember(workspace_id=wid, agent_name="agent-alpha", owner_email="old-owner@issue.test"))
    db.commit()
    with open_read_scope(db, wid):
        access = PostgresApprovalAccess()
        assert access.agent_owner(wid, "agent-alpha") == "old-owner@issue.test"
        with Session(pg) as writer:
            writer.get(WorkspaceMember, (wid, "agent-alpha")).owner_email = "new-owner@issue.test"
            writer.commit()
        assert access.agent_owner(wid, "agent-alpha") == "new-owner@issue.test"
