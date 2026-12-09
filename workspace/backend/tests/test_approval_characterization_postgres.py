"""Approval and public-link commit boundaries through the v80 HTTP routes."""

import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, select, text
from sqlalchemy.orm import Session

from app.models import (
    ApprovalRequest,
    Channel,
    ChannelHumanMember,
    ChannelMember,
    DeviceToken,
    EventRecord,
    FileRecord,
    KanbanTask,
    KnowledgeEntry,
    NotificationRecord,
    PublicShare,
    ResourceGrant,
    WorkspaceMember,
)
from app.storage import get_file_store
from tests.approval_helpers import ask, ask_public, decide, publish_file, upload_public_file
from tests.characterization_helpers import join_share_guest, machine, published_share, saved, share_token, sign_in  # noqa: F401
from tests.postgres_helpers import worker_pg as pg  # noqa: F401
from tests.scheduler_helpers import room, route, run_due_pass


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


def test_agent_consent_and_its_card_survive_a_notice_insert_failure(integration_app, db, pg, workspace, sign_in):
    sign_in(workspace, "consent-owner")
    requester = sign_in(workspace, "consent-requester")
    wid = workspace["id"]
    name = room(db, workspace, "consent-commit-order")
    db.get(WorkspaceMember, (wid, "agent-alpha")).owner_email = "consent-owner@issue.test"
    db.execute(delete(ResourceGrant).where(ResourceGrant.workspace_id == wid, ResourceGrant.resource_kind == "agent",
                                           ResourceGrant.resource_id == "agent-alpha"))
    channel = db.scalar(select(Channel).where(Channel.workspace_id == wid, Channel.name == name))
    db.add_all([
        ChannelMember(channel_id=channel.id, agent_name="agent-alpha"),
        ChannelHumanMember(channel_id=channel.id, user_email="consent-owner@issue.test"),
        ChannelHumanMember(channel_id=channel.id, user_email="consent-requester@issue.test"),
    ])
    db.commit()

    with TestClient(integration_app, raise_server_exceptions=False) as http:
        with reject_write(pg, "notifications", "NEW.recipient_email = 'consent-owner@issue.test'"):
            response = http.post(f"/v1/channels/{name}/agents/agent-alpha/sharing-requests",
                                 headers=requester, json={"network": wid})

    assert response.status_code == 500
    with Session(pg) as reader:
        request, = reader.scalars(select(ApprovalRequest).where(ApprovalRequest.workspace_id == wid)).all()
        assert (request.kind, request.status, request.assignee_email) == (
            "agent_sharing_request", "pending", "consent-owner@issue.test",
        )
        card = reader.get(EventRecord, request.request_event_id)
        assert card.payload["approval"]["id"] == request.id
        assert card.metadata_["target_agents"] == ["__no_response__"]
        assert reader.scalar(select(NotificationRecord.id).where(NotificationRecord.action_ref == request.id)) is None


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


@pytest.mark.parametrize("failing_write", ["decision-event", "task-resume"])
def test_ordinary_pinned_decision_failure_keeps_the_request_pending(
    integration_app, client, db, pg, workspace, sign_in, failing_write,
):
    owner = sign_in(workspace, "review-owner", "owner")
    channel = room(db, workspace, "task:failed-decision")
    task = KanbanTask(workspace_id=workspace["id"], title="Review", channel_name=channel,
                      status="in_progress", created_by="human:review-owner@issue.test")
    db.add(task)
    db.flush()
    task_id = task.id
    db.commit()
    approval_id = saved(ask(client, workspace, channel=channel, source="openagents:declared-agent",
                            assignee_email="review-owner@issue.test"))["id"]
    room_events = select(EventRecord.id).where(
        EventRecord.network_id == workspace["id"], EventRecord.target == f"channel/{channel}",
    )
    with Session(pg) as reader:
        assert reader.get(KanbanTask, task_id).status == "need_input"
        before_decision = set(reader.scalars(room_events))
    if failing_write == "decision-event":
        failure = reject_write(pg, "events", "NEW.source = 'human:review-owner@issue.test'")
    else:
        # The decision event has already been flushed when resuming the task fails.
        failure = reject_write(pg, "kanban_tasks", "OLD.status = 'need_input' AND NEW.status = 'in_progress'",
                               operation="UPDATE")
    with TestClient(integration_app, raise_server_exceptions=False) as http:
        with failure:
            response = decide(http, workspace, approval_id, owner)
    assert response.status_code == 500
    with Session(pg) as reader:
        approval = reader.get(ApprovalRequest, approval_id)
        assert (approval.status, approval.resolved_by, approval.resolution_event_id) == ("pending", None, None)
        assert reader.get(KanbanTask, task_id).status == "need_input"
        assert set(reader.scalars(room_events)) == before_decision


def test_raised_unpinned_card_write_rolls_back_the_request(integration_app, pg, workspace, sign_in):
    sign_in(workspace, "reviewer", "admin")
    with TestClient(integration_app, raise_server_exceptions=False) as http:
        with reject_write(pg, "events", "NEW.payload->>'message_type' = 'approval'"):
            response = ask(http, workspace, assignee_email="reviewer@issue.test")
    assert response.status_code == 500
    with Session(pg) as reader:
        assert reader.scalars(select(ApprovalRequest)).all() == []
        assert reader.scalars(select(NotificationRecord)).all() == []
        assert reader.scalar(select(EventRecord.id).where(EventRecord.payload["message_type"].as_string() == "approval")) is None


def test_due_pass_commits_every_expired_status_before_a_later_notice_fails(
    client, db, pg, workspace, sign_in, caplog,
):
    owner = sign_in(workspace, "share-owner")
    file_id = upload_public_file(client, workspace, owner)
    without_deadline = saved(ask_public(client, workspace, file_id))["id"]
    parked_room = room(db, workspace, "task:parked-review")
    parked = KanbanTask(workspace_id=workspace["id"], channel_name=parked_room, title="Parked",
                        status="need_input", created_by="human:share-owner@issue.test")
    db.add(parked)
    db.commit()
    due_ids = {
        saved(ask(client, workspace, channel=channel))["id"]
        for channel in (parked_room, room(db, workspace, "second-review"))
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
    committed = []

    def observe_commit(session):
        if session.get_bind() is not pg or session.in_nested_transaction():
            return
        with Session(pg) as reader:
            statuses = {reader.get(ApprovalRequest, approval_id).status for approval_id in due_ids}
            notice_count = len(reader.scalars(select(EventRecord.id).where(
                EventRecord.source == "system:approvals",
            )).all())
            committed.append((statuses, notice_count))

    event.listen(Session, "after_commit", observe_commit)
    try:
        run_due_pass()
    finally:
        event.remove(Session, "after_commit", observe_commit)
        with pg.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER reject_later_expiry_notice ON events")
            conn.exec_driver_sql("DROP FUNCTION reject_later_expiry_notice()")
    assert any(record.message == "Approval expiry failed" for record in caplog.records)
    before_first_notice = committed[:next(i for i, (_, count) in enumerate(committed) if count)]
    assert all(statuses == {"pending"} for statuses, _ in before_first_notice)
    assert committed[len(before_first_notice)] == ({"expired"}, 1)
    with Session(pg) as reader:
        for approval_id in due_ids:
            approval = reader.get(ApprovalRequest, approval_id)
            assert (approval.status, approval.resolved_by) == ("expired", "system")
        pending = reader.get(ApprovalRequest, without_deadline)
        assert (pending.status, pending.expires_at) == ("pending", None)
        assert reader.get(KanbanTask, parked.id).status == "need_input"
        (notice,) = reader.scalars(select(EventRecord).where(EventRecord.source == "system:approvals")).all()
        assert notice.metadata_["approval_id"] in due_ids
        assert notice.metadata_["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize("failed_write", [None, "original", "replay"])
def test_raw_dm_checks_the_reviewer_without_a_direct_grant_and_commits_the_held_work_together(
    integration_app, db, pg, workspace, sign_in, failed_write,
):
    sender = sign_in(workspace, "dm-sender")
    reviewer = sign_in(workspace, "dm-reviewer")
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
        if failed_write == "original":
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
        if failed_write == "original":
            assert approvals == notices == events == []
            return
        (approval,), (notice,) = approvals, notices
        assert approval.kind == "service_request" and approval.status == "pending"
        assert approval.policy_requirements["trigger_event_id"] == original["id"]
        assert notice.action_ref == approval.id and notice.recipient_email == "dm-reviewer@issue.test"
        assert {row.id for row in events} == {approval.request_event_id, original["id"]}
        assert reader.get(EventRecord, approval.request_event_id).payload["message_type"] == "approval"
        approval_id, card_id = approval.id, approval.request_event_id

    with TestClient(integration_app, raise_server_exceptions=False) as http:
        if failed_write == "replay":
            with reject_write(pg, "events", "strpos(NEW.payload->>'content', 'Approved by') = 1"):
                assert decide(http, workspace, approval_id, reviewer).status_code == 500
        else:
            decision = saved(decide(http, workspace, approval_id, reviewer))
            assert decision["status"] == "approved"
            repeat = decide(http, workspace, approval_id, reviewer)
            assert (repeat.status_code, repeat.json()["message"]) == (400, "Approval is already approved")

        with Session(pg) as reader:
            approval = reader.get(ApprovalRequest, approval_id)
            trigger = reader.get(EventRecord, original["id"])
            assert trigger.metadata_["target_agents"] == ["__no_response__"]
            rows = reader.scalars(select(EventRecord).where(EventRecord.network_id == ws_id,
                                                           EventRecord.target == trigger.target)).all()
            if failed_write == "replay":
                assert (approval.status, approval.resolved_by, approval.resolution_event_id) == ("pending", None, None)
                assert {row.id for row in rows} == {card_id, trigger.id}
                return
            replay, = [row for row in rows if row.id not in {card_id, trigger.id}]
            assert replay.id == approval.resolution_event_id
            assert (replay.source, replay.target, replay.visibility) == (trigger.source, trigger.target, "direct")
            assert replay.payload["content"].endswith("Task request:\nRun the private report")
            assert replay.metadata_["target_agents"] == ["agent-alpha"]
            assert reader.scalars(select(ApprovalRequest.id)).all() == [approval_id]

        for agent in ("agent-alpha", "agent-beta"):
            inbox = saved(http.get("/v1/events", headers=machine(workspace), params={
                "network": ws_id, "type": "workspace.message.posted", "target_agents": agent,
            }))["events"]
            assert (replay.id in {item["id"] for item in inbox}) == (agent == "agent-alpha")


def test_approval_push_uses_committed_row_and_carries_its_action_link(
    integration_app, client, db, pg, workspace, sign_in, monkeypatch, drain_workspace_executors,
):
    from app.services import push

    reviewer = sign_in(workspace, "reviewer", "admin")
    other = sign_in(workspace, "other")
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
    assert saved(client.get("/v1/account/badge", headers=reviewer)) == {"count": 1}
    assert saved(client.get("/v1/account/badge", headers=other)) == {"count": 0}
    saved(client.patch(f"/v1/notifications/{data['notification_id']}/read", headers=reviewer))
    assert saved(client.get("/v1/account/badge", headers=reviewer)) == {"count": 1}
    assert saved(decide(client, workspace, approval_id, reviewer, "reject"))["status"] == "rejected"
    assert saved(client.get("/v1/account/badge", headers=reviewer)) == {"count": 0}


def test_knowledge_link_approval_and_delete_keep_the_parent_commit(
    integration_app, client, pg, workspace, sign_in,
):
    owner = sign_in(workspace, "knowledge-owner")
    report = "| Result |\n| --- |\n| Ready |"
    entry = saved(client.post("/v1/knowledge", headers=owner, json={
        "network": workspace["id"], "title": "Release notes", "content": report, "visibility": "private",
    }))
    approval = saved(ask_public(client, workspace, entry["id"], headers=owner, kind="knowledge"))
    assert saved(decide(client, workspace, approval["id"], owner))["status"] == "approved"
    with Session(pg) as reader:
        link = reader.scalar(select(PublicShare).where(PublicShare.approval_id == approval["id"]))
        assert (link.resource_kind, link.resource_id, link.title) == ("knowledge", entry["id"], "Release notes")
        decision = reader.get(ApprovalRequest, approval["id"])
        assert reader.get(EventRecord, decision.resolution_event_id).metadata_["target_agents"] == ["agent-alpha"]
        token = link.token
    content = f"/v1/public/shares/{token}/content"
    assert client.get(content).text == report

    path = route(workspace, f"knowledge/{entry['id']}")
    with TestClient(integration_app, raise_server_exceptions=False) as http:
        with reject_write(pg, "public_shares", "OLD.revoked_at IS NULL", operation="UPDATE"):
            assert http.delete(path, headers=owner).status_code == 500
    with Session(pg) as reader:
        assert reader.get(KnowledgeEntry, entry["id"]).status == "active"
        assert reader.scalar(select(PublicShare).where(PublicShare.token == token)).revoked_at is None
    assert client.get(content).text == report

    commits = []

    def observe_commit(session):
        if session.get_bind() is pg:
            with pg.connect() as reader:
                status = reader.scalar(select(KnowledgeEntry.status).where(KnowledgeEntry.id == entry["id"]))
                revoked = reader.scalar(select(PublicShare.revoked_at).where(PublicShare.token == token))
                commits.append((status, revoked is not None))

    event.listen(Session, "before_commit", observe_commit)
    try:
        assert saved(client.delete(path, headers=owner))["status"] == "deleted"
    finally:
        event.remove(Session, "before_commit", observe_commit)
    assert commits[0] == ("active", False)
    assert all(phase in {("active", False), ("deleted", True)} for phase in commits)
    with Session(pg) as reader:
        assert reader.get(KnowledgeEntry, entry["id"]).status == "deleted"
        assert reader.scalar(select(PublicShare).where(PublicShare.token == token)).revoked_at is not None
    assert client.get(content).status_code == 404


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
