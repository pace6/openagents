"""Approval and public-link commit boundaries through the v80 HTTP routes."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, select, text
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import (
    ApprovalRequest, Channel, DeviceToken, EventRecord, FileRecord, IssueThread, KanbanTask, NotificationRecord, PublicShare,
    ResourceGrant, WorkspaceMember,
)
from app.storage import get_file_store
from tests.approval_helpers import ask, ask_public, decide, publish_file, upload_public_file
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import room, route, run_due_pass


@pytest.fixture(autouse=True)
def worker_database(pg, monkeypatch):
    # The timer and notification workers open their own application sessions.
    monkeypatch.setitem(SessionLocal.kw, "bind", pg)


@contextmanager
def reject_write(engine, table, condition, operation="INSERT"):
    """Reject a particular write in the fixture's private schema."""
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE FUNCTION reject_approval_test_insert() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'test rejected approval append';
            END;
            $$
        """)
        conn.exec_driver_sql(f"""
            CREATE TRIGGER reject_approval_test_insert BEFORE {operation} ON {table}
            FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION reject_approval_test_insert()
        """)
    try:
        yield
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP TRIGGER reject_approval_test_insert ON {table}")
            conn.exec_driver_sql("DROP FUNCTION reject_approval_test_insert()")


def wait_for_lock(engine, blocker, query, request):
    deadline = time.monotonic() + 2.5
    sql = text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE datname = current_database() AND query LIKE :query
              AND :blocker = ANY(pg_blocking_pids(pid))
        )
    """)
    with engine.connect() as reader:
        while time.monotonic() < deadline:
            if request.done():
                response = request.result()
                pytest.fail(f"Request completed before taking the expected lock: {response.status_code} {response.text}")
            reader.execute(text("SELECT pg_stat_clear_snapshot()"))
            if reader.scalar(sql, {"query": query, "blocker": blocker}):
                return
            time.sleep(0.02)
    pytest.fail(f"No request waiting on PostgreSQL backend {blocker}")


@pytest.fixture
def expired_artifact(client, workspace, pg, sign_in):
    owner = sign_in(workspace, "share-owner")
    file_id = upload_public_file(client, workspace, owner)
    old_token = saved(publish_file(client, workspace, file_id, owner))["link"]["token"]
    with Session(pg) as writer:
        link = writer.scalar(select(PublicShare).where(PublicShare.token == old_token))
        link.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        writer.commit()
    approval_id = saved(ask_public(client, workspace, file_id))["id"]
    return owner, file_id, old_token, approval_id


@pytest.fixture
def snapshot_gate(monkeypatch):
    """Pause only the first actual snapshot write at the object store boundary."""
    entered, release = Event(), Event()
    store = get_file_store()
    save = store.save

    def gated_save(workspace_id, folder, filename, data):
        if folder.startswith("public-shares/") and not entered.is_set():
            entered.set()
            assert release.wait(8), "Test did not release the first snapshot write"
        return save(workspace_id, folder, filename, data)

    monkeypatch.setattr(store, "save", gated_save)
    return entered, release


@pytest.mark.parametrize("first", ["direct", "approve"])
def test_replacing_expired_link_preserves_both_write_orders_and_the_competing_result(
    integration_app, client, pg, workspace, expired_artifact, snapshot_gate, first,
):
    owner, file_id, old_token, approval_id = expired_artifact
    entered, release = snapshot_gate
    observed = []

    def observe(conn, _cursor, statement, _params, _context, _many):
        if entered.is_set():
            return
        if statement.startswith("UPDATE public_shares "):
            operation = "revoke"
        elif "FROM public_shares" in statement and "FOR NO KEY UPDATE" in statement:
            operation = "lock"
        else:
            return
        revoked = conn.scalar(select(PublicShare.revoked_at).where(PublicShare.token == old_token))
        observed.append((operation, revoked, conn.scalar(text("SELECT pg_backend_pid()"))))

    def direct(http):
        return publish_file(http, workspace, file_id, owner)

    def approve(http):
        return decide(http, workspace, approval_id, owner)

    calls = {"direct": direct, "approve": approve}
    competing = "approve" if first == "direct" else "direct"
    # The approval-first loser returns the winner's link. The direct-first
    # loser reaches the failed approval savepoint fallback and answers 500.
    other_http = TestClient(integration_app, raise_server_exceptions=False)
    event.listen(pg, "after_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=2) as worker:
            winner = worker.submit(calls[first], client)
            try:
                assert entered.wait(5), "First publish did not reach object storage"
                assert len(observed) == 1
                operation, revoked, pid = observed[0]
                assert operation == ("revoke" if first == "direct" else "lock")
                assert (revoked is not None) == (first == "direct")
                with Session(pg) as reader:
                    rows = reader.scalars(select(PublicShare).where(PublicShare.resource_id == file_id)).all()
                    assert [(row.token, row.revoked_at) for row in rows] == [(old_token, None)]
                    assert reader.get(ApprovalRequest, approval_id).status == "pending"
                loser = worker.submit(calls[competing], other_http)
                query = "%FROM public_shares%FOR NO KEY UPDATE%" if first == "direct" else "UPDATE public_shares %"
                wait_for_lock(pg, pid, query, loser)
            finally:
                release.set()
            winner_data = saved(winner.result(timeout=10))
            second_response = loser.result(timeout=10)
    finally:
        event.remove(pg, "after_cursor_execute", observe)
        other_http.close()

    with Session(pg) as reader:
        retired = reader.scalar(select(PublicShare).where(PublicShare.token == old_token))
        new_link = reader.scalar(select(PublicShare).where(
            PublicShare.resource_id == file_id, PublicShare.revoked_at.is_(None)))
        assert retired.revoked_at is not None
        assert new_link.token != old_token
        token = new_link.token
        approval = reader.get(ApprovalRequest, approval_id)
        if first == "direct":
            assert winner_data["link"]["token"] == token
            assert second_response.status_code == 500
            assert approval.status == "pending"
            assert approval.resolution_event_id is None
            assert new_link.approval_id is None
        else:
            assert winner_data["status"] == "approved"
            assert saved(second_response)["link"]["token"] == token
            assert approval.status == "approved"
            assert new_link.approval_id == approval_id
    assert client.get(f"/v1/public/shares/{token}/content").content == b"report"


def test_second_decision_waits_on_the_approval_row_until_the_first_commits(
    client, pg, workspace, expired_artifact, snapshot_gate,
):
    owner, _, _, approval_id = expired_artifact
    entered, release = snapshot_gate
    lock_owner = []

    def observe(conn, _cursor, statement, _params, _context, _many):
        if not entered.is_set() and "FROM approvals" in statement and "FOR UPDATE" in statement:
            lock_owner.append(conn.scalar(text("SELECT pg_backend_pid()")))

    event.listen(pg, "after_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=2) as worker:
            accept = worker.submit(decide, client, workspace, approval_id, owner)
            try:
                assert entered.wait(5), "Approval did not reach object storage"
                with Session(pg) as reader:
                    assert reader.get(ApprovalRequest, approval_id).status == "pending"
                reject = worker.submit(decide, client, workspace, approval_id, owner, "reject")
                assert len(lock_owner) == 1
                wait_for_lock(pg, lock_owner[0], "%FROM approvals%FOR UPDATE%", reject)
            finally:
                release.set()
            assert saved(accept.result(timeout=10))["status"] == "approved"
            rejected = reject.result(timeout=10)
    finally:
        event.remove(pg, "after_cursor_execute", observe)
    assert rejected.status_code == 400
    assert rejected.json()["message"] == "Approval is already approved"
    with Session(pg) as reader:
        row = reader.get(ApprovalRequest, approval_id)
        assert row.status == "approved"
        assert row.resolution_event_id is not None


def test_request_and_card_commit_before_the_task_and_notification(
    integration_app, db, pg, workspace, sign_in,
):
    sign_in(workspace, "reviewer")
    channel = room(db, workspace, "task:commit-order")
    task = KanbanTask(workspace_id=workspace["id"], title="Review", channel_name=channel,
                      status="in_progress", created_by="human:reviewer@issue.test")
    db.add(task)
    db.commit()
    with TestClient(integration_app, raise_server_exceptions=False) as http:
        with reject_write(pg, "notifications", "NEW.recipient_email = 'reviewer@issue.test'"):
            response = ask(http, workspace, channel=channel, source="openagents:declared-agent",
                           assignee_email="reviewer@issue.test")
    assert response.status_code == 500
    with Session(pg) as reader:
        approval = reader.scalar(select(ApprovalRequest).where(ApprovalRequest.workspace_id == workspace["id"]))
        assert approval.status == "pending"
        card = reader.get(EventRecord, approval.request_event_id)
        assert card.payload["message_type"] == "approval"
        assert card.payload["approval"]["id"] == approval.id
        assert reader.scalar(select(NotificationRecord.id).where(NotificationRecord.action_ref == approval.id)) is None
        assert reader.get(KanbanTask, task.id).status == "in_progress"


def test_pinned_decision_append_failure_rolls_back_the_decision_and_the_link(
    integration_app, client, pg, workspace, expired_artifact, monkeypatch,
):
    owner, file_id, old_token, approval_id = expired_artifact
    store = get_file_store()
    save = store.save
    created_keys = []

    def record_save(workspace_id, folder, filename, data):
        key = save(workspace_id, folder, filename, data)
        if folder.startswith("public-shares/"):
            created_keys.append(key)
        return key

    monkeypatch.setattr(store, "save", record_save)
    with TestClient(integration_app, raise_server_exceptions=False) as http:
        with reject_write(pg, "events", "NEW.source = 'human:share-owner@issue.test'"):
            response = decide(http, workspace, approval_id, owner)
    assert response.status_code == 500
    with Session(pg) as reader:
        approval = reader.get(ApprovalRequest, approval_id)
        assert approval.status == "pending"
        assert approval.resolution_event_id is None
        rows = reader.scalars(select(PublicShare).where(PublicShare.resource_id == file_id)).all()
        assert [(row.token, row.revoked_at) for row in rows] == [(old_token, None)]
    (stranded_key,) = created_keys
    assert store.read(stranded_key) == b"report"


def test_due_pass_commits_every_expired_status_before_a_later_notice_fails(
    client, db, pg, workspace, sign_in, caplog,
):
    owner = sign_in(workspace, "share-owner")
    file_id = upload_public_file(client, workspace, owner)
    without_deadline = saved(ask_public(client, workspace, file_id))["id"]
    due_ids = {
        saved(ask(client, workspace, channel=room(db, workspace, name)))["id"]
        for name in ("first-review", "second-review")
    }
    with Session(pg) as writer:
        for approval_id in due_ids:
            writer.get(ApprovalRequest, approval_id).expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        writer.commit()

    # Let the first expiry notice commit. Reject the next one regardless of
    # row order, which the expiry query does not specify.
    with pg.begin() as conn:
        conn.exec_driver_sql("""
            CREATE FUNCTION reject_later_expiry_notice() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF EXISTS (SELECT 1 FROM events WHERE source = 'system:approvals') THEN
                    RAISE EXCEPTION 'test rejected the second expiry notice';
                END IF;
                RETURN NEW;
            END;
            $$
        """)
        conn.exec_driver_sql("""
            CREATE TRIGGER reject_later_expiry_notice BEFORE INSERT ON events
            FOR EACH ROW WHEN (NEW.source = 'system:approvals') EXECUTE FUNCTION reject_later_expiry_notice()
        """)
    try:
        run_due_pass()
    finally:
        with pg.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER reject_later_expiry_notice ON events")
            conn.exec_driver_sql("DROP FUNCTION reject_later_expiry_notice()")
    assert any(record.message == "Approval expiry failed" for record in caplog.records)
    with Session(pg) as reader:
        for approval_id in due_ids:
            approval = reader.get(ApprovalRequest, approval_id)
            assert (approval.status, approval.resolved_by) == ("expired", "system")
        pending = reader.get(ApprovalRequest, without_deadline)
        assert (pending.status, pending.expires_at) == ("pending", None)
        (notice,) = reader.scalars(select(EventRecord).where(EventRecord.source == "system:approvals")).all()
        assert notice.metadata_["approval_id"] in due_ids
        assert notice.metadata_["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize("reject_original", [False, True])
def test_raw_dm_checks_the_reviewer_without_a_direct_grant_and_commits_the_held_work_together(
    integration_app, db, pg, workspace, sign_in, reject_original,
):
    sender = sign_in(workspace, "dm-sender")
    sign_in(workspace, "dm-reviewer")
    ws_id = workspace["id"]
    member = db.get(WorkspaceMember, (ws_id, "agent-alpha"))
    member.owner_email = "test@example.com"
    member.request_approver_email = "dm-reviewer@issue.test"
    db.execute(delete(ResourceGrant).where(ResourceGrant.workspace_id == ws_id,
                                          ResourceGrant.resource_kind == "agent",
                                          ResourceGrant.resource_id == "agent-alpha"))
    db.commit()

    def send(http):
        return http.post("/v1/events", headers=sender, json={
            "network": ws_id, "type": "workspace.message.posted", "source": "human:declared@example.test",
            "target": "openagents:agent-alpha", "visibility": "direct",
            "payload": {"content": "Run the private report", "message_type": "chat"},
        })

    with TestClient(integration_app, raise_server_exceptions=False) as http:
        assert http.post("/v1/agents/agent-alpha/requests", headers=sender, json={
            "network": ws_id, "content": "Run the private report",
        }).status_code == 403
        if reject_original:
            with reject_write(pg, "events", "NEW.payload->>'content' = 'Run the private report'"):
                assert send(http).status_code == 500
        else:
            original = saved(send(http))
            assert original["source"] == "human:dm-sender@issue.test"
            assert original["metadata"]["target_agents"] == ["__no_response__"]
    with Session(pg) as reader:
        approvals = reader.scalars(select(ApprovalRequest).where(ApprovalRequest.workspace_id == ws_id)).all()
        notices = reader.scalars(select(NotificationRecord).where(NotificationRecord.workspace_id == ws_id,
                                                                  NotificationRecord.kind == "approval")).all()
        events = reader.scalars(select(EventRecord).where(EventRecord.network_id == ws_id,
                                                          EventRecord.target == "openagents:agent-alpha")).all()
        if reject_original:
            assert approvals == notices == events == []
        else:
            (approval,), (notice,) = approvals, notices
            assert approval.kind == "service_request" and approval.status == "pending"
            assert approval.policy_requirements["trigger_event_id"] == original["id"]
            assert notice.action_ref == approval.id and notice.recipient_email == "dm-reviewer@issue.test"
            assert {row.id for row in events} == {approval.request_event_id, original["id"]}
            assert reader.get(EventRecord, approval.request_event_id).payload["message_type"] == "approval"


def test_issue_retirement_expires_its_pending_approval_without_a_resolution_post(
    client, db, pg, workspace, sign_in,
):
    author = sign_in(workspace, "issue-author")
    issue = saved(client.post(route(workspace, "issues"), headers=author, json={"title": "Review report"}))
    work_room = room(db, workspace, "issue-work-review")
    channel_id = db.scalar(select(Channel.id).where(Channel.workspace_id == workspace["id"],
                                                   Channel.name == work_room))
    db.add(IssueThread(issue_id=issue["id"], channel_id=channel_id))
    db.commit()
    approval_id = saved(ask(client, workspace, channel=work_room))["id"]
    other_id = saved(ask(client, workspace))["id"]

    saved(client.delete(route(workspace, f"issues/{issue['id']}"), headers=author))
    with Session(pg) as reader:
        approval = reader.get(ApprovalRequest, approval_id)
        assert approval.status == "expired" and approval.resolution_event_id is None
        assert reader.get(ApprovalRequest, other_id).status == "pending"
        notes = reader.scalars(select(NotificationRecord).where(NotificationRecord.action_ref == approval_id)).all()
        assert notes and all(note.status == "dismissed" for note in notes)
        events = reader.scalars(select(EventRecord).where(
            EventRecord.network_id == workspace["id"],
            EventRecord.metadata_["approval_id"].as_string() == approval_id)).all()
        assert [e.id for e in events] == [approval.request_event_id]


def test_approval_push_uses_committed_row_and_carries_its_action_link(
    integration_app, client, db, pg, workspace, sign_in, monkeypatch, drain_workspace_executors,
):
    from app.services import push

    sign_in(workspace, "reviewer", "admin")
    db.add_all([
        DeviceToken(workspace_id=workspace["id"], user_email="reviewer@issue.test",
                    device_type="android", fcm_token="reviewer-test-device"),
        DeviceToken(workspace_id=workspace["id"], user_email="other@issue.test",
                    device_type="android", fcm_token="other-test-device"),
    ])
    db.commit()
    sent = []

    def transport(tokens, alert, data):
        with Session(pg) as reader:
            notice = reader.get(NotificationRecord, data["notification_id"])
            sent.append((tokens, data, notice.action_ref if notice else None))
        return len(tokens), []

    monkeypatch.setattr(push, "send_push", transport)
    with pg.begin() as conn:
        conn.exec_driver_sql("""
            CREATE FUNCTION reject_approval_notice_at_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'test rejected notification commit';
            END;
            $$
        """)
        conn.exec_driver_sql("""
            CREATE CONSTRAINT TRIGGER reject_approval_notice_at_commit
            AFTER INSERT ON notifications DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION reject_approval_notice_at_commit()
        """)
    try:
        with TestClient(integration_app, raise_server_exceptions=False) as http:
            assert ask(http, workspace, source="openagents:declared-agent", assignee_email="reviewer@issue.test",
                       action="Rolled back notification").status_code == 500
    finally:
        with pg.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER reject_approval_notice_at_commit ON notifications")
            conn.exec_driver_sql("DROP FUNCTION reject_approval_notice_at_commit()")
    drain_workspace_executors()
    assert sent == []
    with Session(pg) as reader:
        assert reader.scalars(select(NotificationRecord)).all() == []
    approval_id = saved(ask(client, workspace, source="openagents:declared-agent",
                            assignee_email="reviewer@issue.test", action="Committed notification"))["id"]
    drain_workspace_executors()
    (tokens, data, action), = sent
    assert tokens == ["reviewer-test-device"]
    assert data["reason"] == "approval"
    assert data["channel"] == workspace["channel"]["name"]
    assert data["action_ref"] == action == approval_id


@pytest.mark.parametrize("file_change", ["trash", "replace"])
def test_file_change_and_public_link_transition_share_the_parent_commit(
    integration_app, client, pg, workspace, sign_in, file_change,
):
    owner = sign_in(workspace, "file-owner")
    first = saved(client.post("/v1/files/upload", headers=owner, data={"network": workspace["id"]},
                              files={"files": ("linked.txt", b"report", "text/plain")}))
    file_id = first["files"][0]["id"]
    token = saved(publish_file(client, workspace, file_id, owner))["link"]["token"]

    def change(http):
        if file_change == "trash":
            return http.post("/v1/files/trash", headers=owner,
                             json={"network": workspace["id"], "file_ids": [file_id]})
        return http.post("/v1/files/upload", headers=owner,
                         files={"files": ("linked.txt", b"new body", "text/plain")},
                         data={"network": workspace["id"], "on_conflict": "replace"})

    with TestClient(integration_app, raise_server_exceptions=False) as http:
        with reject_write(pg, "public_shares", "OLD.revoked_at IS NULL", operation="UPDATE"):
            assert change(http).status_code == 500
    with Session(pg) as reader:
        original = reader.get(FileRecord, file_id)
        rows = reader.scalars(select(FileRecord).where(FileRecord.workspace_id == workspace["id"],
                                                       FileRecord.filename == original.filename)).all()
        assert [(item.id, item.status) for item in rows] == [(file_id, "active")]
        link = reader.scalar(select(PublicShare).where(PublicShare.token == token))
        assert link.resource_id == file_id and link.revoked_at is None

    data = saved(change(client))
    with Session(pg) as reader:
        assert reader.get(FileRecord, file_id).status == "deleted"
        link = reader.scalar(select(PublicShare).where(PublicShare.token == token))
        if file_change == "trash":
            assert link.revoked_at is not None
            assert client.get(f"/v1/public/shares/{token}/content").status_code == 404
        else:
            new_id = data["files"][0]["id"]
            assert new_id != file_id
            assert reader.get(FileRecord, new_id).status == "active"
            assert link.resource_id == new_id and link.revoked_at is None
            assert client.get(f"/v1/public/shares/{token}/content").content == b"report"
