"""Wire and storage pins for v80 Approval and Sharing with real credentials."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, select
from sqlalchemy.orm import Session

from app.models import (
    AgentPin, ApprovalRequest, Channel, ChannelAgentSharing, ChannelHumanMember, ChannelMember, CloudAgentConfig, EventRecord,
    FileRecord, Node, NotificationRecord, PublicShare, ResourceGrant, User, Workspace, WorkspaceInvite,
    WorkspaceMember, WorkspaceMembership,
)
from app.services.bot_issues import run_reference
from app.storage import get_file_store
from tests.approval_helpers import ask, ask_public, decide, publish_file, upload_file, upload_public_file
from tests.characterization_helpers import (
    join_share_guest, machine, published_share, saved, share_token, sign_in,  # noqa: F401
)
from tests.scheduler_helpers import room, route, run_due_pass


def assert_error(response, status, message):
    assert response.status_code == status, response.text
    assert response.json()["message"] == message


def test_approval_and_notification_lists_apply_different_scopes_than_their_id_routes(
    client, db, workspace, sign_in,
):
    admin = sign_in(workspace, "reviewer", "admin")
    outsider = sign_in(workspace, "outsider", "viewer")
    named_reader = sign_in(workspace, "named-reader")
    private = room(db, workspace, "restricted-review", visibility="private", owner="reviewer@issue.test")
    approval = saved(ask(client, workspace, channel=private, source="openagents:declared-agent",
                         requester_email="named-reader@issue.test", assignee_email="reviewer@issue.test"))
    approval_id = approval["id"]
    assert approval["requested_by"] == "declared-agent"
    assert approval["assignee_email"] == "reviewer@issue.test"
    with Session(db.get_bind()) as reader:
        row = reader.scalar(select(NotificationRecord).where(NotificationRecord.action_ref == approval_id))
        notice_id = row.id
        card = reader.get(EventRecord, reader.get(ApprovalRequest, approval_id).request_event_id)
        assert card.payload["requester_email"] == "named-reader@issue.test"
        assert row.recipient_email == "reviewer@issue.test"

    result = saved(client.get(route(workspace, "approvals"), headers=outsider))
    assert [item["id"] for item in result["approvals"]] == [approval_id]
    assert result["pending_by_agent"] == {"declared-agent": 1}
    assert saved(client.get(route(workspace, f"approvals/{approval_id}"), headers=outsider))["id"] == approval_id
    assert_error(decide(client, workspace, approval_id, {**outsider, **machine(workspace)}),
                 403, "This action requires admin approval; your role is viewer")
    for person in (outsider, named_reader):
        assert saved(client.get(route(workspace, "notifications"), headers=person)) == {
            "notifications": [], "unread_count": 0,
        }
    pending = saved(client.get(route(workspace, "notifications"), headers=admin))["notifications"]
    assert [(item["action_ref"], item["approval_status"]) for item in pending] == [(approval_id, "pending")]

    # The ID routes accept the viewer even though the list did not show the row.
    assert saved(client.get(f"/v1/notifications/{notice_id}", headers=outsider))["id"] == notice_id
    read_all = saved(client.patch(route(workspace, "notifications/read-all"), headers=outsider))
    assert read_all["updated_count"] == 1
    with Session(db.get_bind()) as reader:
        assert reader.get(NotificationRecord, notice_id).is_read

    assert saved(decide(client, workspace, approval_id, admin, "reject"))["status"] == "rejected"
    resolved = saved(client.get(route(workspace, "notifications"), headers=admin))["notifications"]
    assert [(item["action_ref"], item["approval_status"]) for item in resolved] == [(approval_id, "rejected")]
    assert saved(client.delete(f"/v1/notifications/{notice_id}", headers=outsider))["status"] == "dismissed"
    with Session(db.get_bind()) as reader:
        assert reader.get(NotificationRecord, notice_id).status == "dismissed"


def test_notification_list_checks_private_room_even_for_its_named_recipient(
    client, db, workspace, sign_in,
):
    reviewer = sign_in(workspace, "reviewer", "admin")
    room_owner = sign_in(workspace, "room-owner")
    restricted = room(db, workspace, "restricted", visibility="private", owner="room-owner@issue.test")
    visible = saved(ask(client, workspace, source="openagents:declared-agent", assignee_email="reviewer@issue.test"))
    hidden = saved(ask(client, workspace, channel=restricted, source="openagents:declared-agent",
                       assignee_email="reviewer@issue.test"))
    with Session(db.get_bind()) as writer:
        signal = NotificationRecord(workspace_id=workspace["id"], created_by="human:room-owner@issue.test",
                                    title="Mention", message="Mention", kind="mention",
                                    recipient_email="reviewer@issue.test")
        writer.add(signal)
        writer.commit()
        signal_id = signal.id
    notices = saved(client.get(route(workspace, "notifications"), headers=reviewer))
    assert [item["action_ref"] for item in notices["notifications"]] == [visible["id"]]
    assert saved(client.patch(route(workspace, "notifications/read-all"), headers=reviewer))["updated_count"] == 2
    with Session(db.get_bind()) as reader:
        assert not reader.get(NotificationRecord, signal_id).is_read
        assert reader.scalar(select(NotificationRecord.is_read).where(NotificationRecord.action_ref == hidden["id"]))
    assert saved(client.patch(f"/v1/notifications/{signal_id}/read", headers=room_owner)) == {
        "id": signal_id, "is_read": True,
    }
    with Session(db.get_bind()) as reader:
        signal = reader.get(NotificationRecord, signal_id)
        assert signal.is_read and signal.read_at is not None


def test_approval_gate_and_payload_refusals_precede_lookup_and_actor_checks(client, db, workspace, sign_in):
    viewer = sign_in(workspace, "viewer", "viewer")
    with Session(db.get_bind()) as writer:
        writer.get(Workspace, workspace["id"]).require_login = True
        writer.commit()
    assert_error(ask(client, {**workspace, "id": str(uuid.uuid4())}, kind="invalid", headers={}),
                 404, "Network not found")
    assert_error(ask(client, workspace, kind="invalid", headers={}), 401, "Invalid credentials")
    assert_error(ask(client, workspace, kind="invalid", action="", channel=""), 400, "Unsupported approval kind")
    assert_error(ask(client, workspace, action="", channel=""), 400, "action is required")
    assert_error(ask(client, workspace, channel=""), 400, "channel is required")

    approval = saved(ask(client, workspace, source="openagents:declared-agent"))
    assert_error(decide(client, workspace, "absent", viewer), 404, "Approval not found")
    assert_error(decide(client, workspace, approval["id"], machine(workspace)),
                 403, "Sign in as a workspace member to resolve approvals")
    assert_error(decide(client, workspace, approval["id"], {**machine(workspace), **viewer}),
                 403, "This action requires admin approval; your role is viewer")
    with Session(db.get_bind()) as writer:
        writer.get(Workspace, workspace["id"]).require_login = False
        writer.commit()
    resolved = saved(decide(client, workspace, approval["id"], machine(workspace)))
    assert (resolved["status"], resolved["resolved_by"], resolved["resolved_by_role"]) == ("approved", "token", "owner")
    assert_error(decide(client, workspace, approval["id"], viewer), 400, "Approval is already approved")


def test_approval_routes_accept_unscoped_nodes_but_refuse_room_scoped_ones(client, db, workspace):
    db.add_all([
        Node(workspace_id=workspace["id"], node_key="approval-unscoped", token="approval-unscoped-token"),
        Node(workspace_id=workspace["id"], node_key="approval-scoped", token="approval-scoped-token",
             scope_channel=workspace["channel"]["name"], scope_agent="agent-alpha"),
    ])
    db.commit()
    scoped = {"X-Workspace-Token": "approval-scoped-token"}
    unscoped = {"X-Workspace-Token": "approval-unscoped-token"}
    assert_error(ask(client, workspace, headers=scoped), 401, "Invalid credentials")
    assert_error(client.get(route(workspace, "approvals"), headers=scoped), 401, "Invalid credentials")
    approval = saved(ask(client, workspace, headers=unscoped))
    detail = route(workspace, f"approvals/{approval['id']}")
    assert saved(client.get(detail, headers=unscoped))["id"] == approval["id"]
    assert_error(client.get(detail, headers=scoped), 401, "Invalid credentials")
    assert_error(decide(client, workspace, approval["id"], unscoped),
                 403, "Sign in as a workspace member to resolve approvals")
    network_tool = client.post(route(workspace, "bot-tools/agent"), headers=machine(workspace),
                               json={"agent_name": "agent-alpha", "channel": workspace["channel"]["name"],
                                     "tool": "workspace_check_approval",
                                     "args": {"approval_id": approval["id"]}})
    assert network_tool.status_code == 422
    assert network_tool.json() == {"detail": "Unknown tool"}


def test_a_guest_link_grants_no_workspace_approval_credentials(client):
    published = published_share(client)
    jam = {**published, "id": published["workspaceId"]}
    token = share_token(jam)
    guest = join_share_guest(client, token)
    headers = {"X-Guest-Session": guest["session"]}
    assert client.get(f"/v1/guest-links/public/{token}", headers=headers).status_code == 200
    assert saved(client.get(route(jam, "approvals"), headers=machine(jam)))["approvals"] == []
    assert_error(client.get(route(jam, "approvals"), headers=headers), 401, "Invalid credentials")
    assert_error(ask(client, jam, headers=headers), 401, "Invalid credentials")
    assert_error(client.get(route(jam, "notifications"), headers=headers), 401, "Invalid credentials")


def test_refused_unpinned_card_leaves_the_approval_and_notification_saved(client, db, workspace, sign_in):
    reviewer = sign_in(workspace, "reviewer", "admin")
    with Session(db.get_bind()) as writer:
        ws = writer.get(Workspace, workspace["id"])
        ws.password_hash = None
        ws.require_login = True
        writer.commit()
    approval = saved(ask(client, workspace, headers=reviewer, source="openagents:declared-agent",
                         assignee_email="reviewer@issue.test"))
    with Session(db.get_bind()) as reader:
        record = reader.get(ApprovalRequest, approval["id"])
        assert record.status == "pending"
        assert record.request_event_id is not None
        assert reader.get(EventRecord, record.request_event_id) is None
        assert reader.scalar(select(NotificationRecord.recipient_email).where(
            NotificationRecord.action_ref == record.id)) == "reviewer@issue.test"


def test_signed_tool_derives_the_requester_rejects_dm_context_and_checks_only_its_own_requests(
    client, db, workspace, sign_in,
):
    sign_in(workspace, "caller")
    admin = sign_in(workspace, "unrelated-admin", "admin")
    sign_in(workspace, "bot-owner")
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "bot-owner@issue.test"
    alpha = CloudAgentConfig(workspace_id=workspace["id"], agent_name="agent-alpha",
                             provider="changbot", model="changbot", api_key="test", status="active")
    beta = CloudAgentConfig(workspace_id=workspace["id"], agent_name="agent-beta",
                            provider="changbot", model="changbot", api_key="test", status="active")
    saved(client.post("/v1/join", json={"network": workspace["id"], "agent_name": "agent-beta",
                                       "token": workspace["token"]}))
    db.add_all([alpha, beta])
    db.commit()
    channel = workspace["channel"]["name"]

    def tool(config, target, name, **args):
        ref = run_reference(config, target, "human:caller@issue.test")
        return saved(client.post("/v1/bot-tools", json={"reference": ref, "tool": name, "args": args}))

    rejected = tool(alpha, "human:caller@issue.test", "workspace_request_approval",
                    action="Send a report privately")
    assert rejected == {"ok": False, "text": "Approvals are asked for in a room, not in a direct chat: ask the person here instead."}
    asked = tool(alpha, f"channel/{channel}", "workspace_request_approval",
                 action="Send a report", kind="external_send", source="openagents:agent-beta",
                 requester_email="owner@issue.test")
    assert asked["ok"] is True and asked["text"].startswith("PENDING:")
    assert "then end your turn" in asked["text"]
    with Session(db.get_bind()) as reader:
        (row,) = reader.scalars(select(ApprovalRequest)).all()
        assert row.requested_by == "agent-alpha" and row.assignee_email == "bot-owner@issue.test"
        assert row.policy_requirements["owner_only"] is True
        card = reader.get(EventRecord, row.request_event_id)
        assert card.payload["requester_email"] == "caller@issue.test"
        approval_id = row.id
    check = tool(alpha, f"channel/{channel}", "workspace_check_approval", approval_id=approval_id)
    assert check == asked
    forbidden = tool(beta, f"channel/{channel}", "workspace_check_approval", approval_id=approval_id)
    assert forbidden == {"ok": False, "text": "No approval with that id that you asked for."}
    assert_error(decide(client, workspace, approval_id, admin), 403,
                 "This request is addressed to bot-owner@issue.test; only they or an admin may resolve it")
    with Session(db.get_bind()) as reader:
        assert reader.get(ApprovalRequest, approval_id).status == "pending"


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_artifact_link_checks_location_before_credentials_and_separates_read_from_management(
    client, workspace, sign_in, method,
):
    owner = sign_in(workspace, "file-owner")
    reader = sign_in(workspace, "other-member")
    file_id = upload_public_file(client, workspace, owner)
    key = {"network": workspace["id"], "kind": "file", "id": file_id}

    def call(headers, **changes):
        query = {**key, **changes}
        payload = {"json": query} if method == "POST" else {"params": query}
        return client.request(method, "/v1/public-shares", headers=headers, **payload)

    invalid = {"X-Workspace-Token": "invalid-credential"}
    assert_error(call(invalid, network="absent", kind="other"), 400, "kind must be file or knowledge")
    assert_error(call(invalid, network="absent"), 404, "Not found")
    assert_error(call(invalid, id=str(uuid.uuid4())), 404, "Not found")
    assert_error(call(invalid), 401, "Invalid workspace credentials")
    if method == "GET":
        token = saved(publish_file(client, workspace, file_id, owner))["link"]["token"]
        assert saved(call(owner))["link"]["token"] == token
        readback = saved(call(reader))
        assert readback["can_manage"] is False and readback["link"]["active"] is True
        assert set(readback["link"]) == {"active", "created_at", "snapshot_at", "expires_at"}
    elif method == "POST":
        assert_error(call(machine(workspace)), 403, "Only a signed-in person can create a public link")
        assert_error(call(reader), 403, "Only the artifact's owner or an admin can create a public link")
    else:
        error = "Only the artifact's owner or an admin can revoke a public link"
        assert_error(call(machine(workspace)), 403, error)
        assert_error(call(reader), 403, error)


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_public_share_requires_read_access_even_for_a_signed_admin(client, workspace, sign_in, method):
    owner = sign_in(workspace, "artifact-owner")
    admin = sign_in(workspace, "artifact-admin", "admin")
    file_id = upload_file(client, workspace, owner, visibility="private")
    token = saved(publish_file(client, workspace, file_id, owner))["link"]["token"]
    query = {"network": workspace["id"], "kind": "file", "id": file_id}
    payload = {"json": query} if method == "POST" else {"params": query}

    response = client.request(method, "/v1/public-shares", headers=admin, **payload)

    assert_error(response, 403, "No access to this artifact")
    assert saved(client.get("/v1/public-shares", params=query, headers=owner))["link"]["token"] == token


def test_public_share_dedupe_uses_artifact_and_room_but_ignores_agent_reason_and_expiry(
    client, db, workspace, sign_in,
):
    owner = sign_in(workspace, "file-owner")
    reviewer = sign_in(workspace, "reviewer")
    file_id = upload_public_file(client, workspace, owner)
    private = room(db, workspace, "private-link-room", visibility="private", owner="file-owner@issue.test")
    expiry = datetime.now(timezone.utc) + timedelta(days=1)
    first = saved(ask_public(client, workspace, file_id, channel=private,
                            source="openagents:unregistered", expires_at=expiry.isoformat()))
    repeat = saved(ask_public(client, workspace, file_id, channel=private, source="openagents:another",
                             reason="A different reason", expires_at=(expiry + timedelta(days=1)).isoformat()))
    assert repeat == first
    other_artifact = upload_public_file(client, workspace, owner, name="other-report.txt")
    other_file_request = saved(ask_public(client, workspace, other_artifact, channel=private))
    other_room_request = saved(ask_public(client, workspace, file_id))
    assert len({first["id"], other_file_request["id"], other_room_request["id"]}) == 3
    assert_error(ask_public(client, workspace, file_id, headers=reviewer, channel="absent", source=None),
                 404, "Thread not found")
    assert_error(ask_public(client, workspace, file_id, headers=reviewer, channel=private, source=None),
                 400, "Only an agent files a request; a signed-in person creates the link directly")
    with Session(db.get_bind()) as writer:
        row = writer.get(ApprovalRequest, first["id"])
        assert row.requested_by == "unregistered"
        assert row.expires_at is None
        assert row.policy_requirements["share_expires_at"] == expiry.isoformat()
        assert "Share the report" in row.details and "A different reason" not in row.details
        policy = {**row.policy_requirements, "share_expires_at": (expiry - timedelta(days=2)).isoformat()}
        row.policy_requirements = policy
        writer.commit()

    forbidden = decide(client, workspace, first["id"], reviewer)
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "Only the artifact's owner or an admin can approve a public link"
    expired = decide(client, workspace, first["id"], owner)
    assert expired.status_code == 400
    assert expired.json()["detail"] == "The expiry the agent asked for has passed. Reject this request and ask again."
    assert saved(decide(client, workspace, first["id"], reviewer, "reject"))["status"] == "rejected"
    with Session(db.get_bind()) as reader:
        assert reader.scalar(select(PublicShare.id).where(PublicShare.resource_id == file_id)) is None


@pytest.mark.parametrize("replace_expired", [False, True])
def test_approval_prepares_storage_before_flushing_its_rows(
    client, db, workspace, sign_in, monkeypatch, replace_expired,
):
    owner = sign_in(workspace, "mia")
    file_id = upload_public_file(client, workspace, owner, b"# done", "report.md", "text/markdown")
    engine = db.get_bind()
    expired_token = None
    if replace_expired:
        expired_token = saved(publish_file(client, workspace, file_id, owner))["link"]["token"]
        with Session(engine) as writer:
            old = writer.scalars(select(PublicShare).where(PublicShare.token == expired_token)).one()
            old.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            writer.commit()
    approval_id = saved(ask_public(client, workspace, file_id))["id"]
    order = []
    store = get_file_store()
    save = store.save

    def observe_save(workspace_id, folder, filename, data):
        key = save(workspace_id, folder, filename, data)
        if folder.startswith("public-shares/"):
            order.append("storage completed")
        return key

    def observe_write(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lower().lstrip()
        if sql.startswith("update approvals "):
            order.append("approval updated")
        elif sql.startswith("update public_shares "):
            order.append("old link revoked")
        elif sql.startswith("insert into public_shares "):
            order.append("link inserted")

    monkeypatch.setattr(store, "save", observe_save)
    event.listen(engine, "before_cursor_execute", observe_write)
    try:
        saved(decide(client, workspace, approval_id, owner))
    finally:
        event.remove(engine, "before_cursor_execute", observe_write)
    completed, *writes = order
    assert completed == "storage completed"
    assert {"approval updated", "link inserted"} <= set(writes)
    assert ("old link revoked" in writes) is replace_expired
    with Session(engine) as reader:
        if expired_token is not None:
            old = reader.scalars(select(PublicShare).where(PublicShare.token == expired_token)).one()
            assert old.revoked_at is not None
        link = reader.scalars(select(PublicShare).where(
            PublicShare.resource_id == file_id, PublicShare.revoked_at.is_(None),
        )).one()
        assert link.approval_id == approval_id


def test_approval_checks_knowledge_body_but_copies_the_current_embedded_image(client, db, workspace, sign_in):
    owner = sign_in(workspace, "knowledge-owner")
    image_id = upload_public_file(client, workspace, owner, b"image at request time", "chart.png", "image/png")
    body = f"Report\n\n![chart](/v1/files/{image_id})"
    entry = saved(client.post("/v1/knowledge", headers=owner, json={
        "network": workspace["id"], "title": "Public chart", "content": body, "visibility": "public",
    }))
    request = saved(client.post("/v1/public-shares/requests", headers=machine(workspace), json={
        "network": workspace["id"], "kind": "knowledge", "id": entry["id"],
        "channel": workspace["channel"]["name"], "source": "openagents:agent-alpha",
    }))
    with Session(db.get_bind()) as reader:
        key = reader.get(FileRecord, image_id).storage_key
    # A changed storage object leaves the entry's primary bytes intact.
    file_workspace, folder, filename = key.split("/", 2)
    assert get_file_store().save(file_workspace, folder, filename, b"image at decision time") == key
    assert saved(decide(client, workspace, request["id"], owner))["status"] == "approved"
    with Session(db.get_bind()) as reader:
        link = reader.scalar(select(PublicShare).where(PublicShare.approval_id == request["id"]))
        token = link.token
    assert client.get(f"/v1/public/shares/{token}/content").text == "Report\n\n![chart](oa-share-asset:0)"
    assert client.get(f"/v1/public/shares/{token}/assets/0").content == b"image at decision time"


@pytest.mark.parametrize("kind", ["file", "knowledge"])
def test_private_artifact_request_uses_signed_person_access_and_declared_agent_source(
    client, db, workspace, sign_in, kind,
):
    owner = sign_in(workspace, "file-owner")
    reader = sign_in(workspace, "other-member")
    if kind == "file":
        artifact_id = upload_file(client, workspace, owner, visibility="private")
    else:
        artifact_id = saved(client.post("/v1/knowledge", headers=owner, json={
            "network": workspace["id"], "title": "Private report", "content": "Notes", "visibility": "private",
        }))["id"]
    share = route(workspace, "public-shares") + f"&kind={kind}&id={artifact_id}"
    assert_error(client.get(share, headers=reader), 403, "No access to this artifact")
    assert client.get(share, headers=owner).status_code == 200
    assert_error(ask_public(client, workspace, artifact_id, headers={**machine(workspace), **reader}, kind=kind),
                 403, "No access to this artifact")

    request = saved(ask_public(client, workspace, artifact_id, headers=owner, kind=kind,
                               source="openagents:declared-agent"))
    assert request["requested_by"] == "declared-agent"
    with Session(db.get_bind()) as committed:
        row = committed.get(ApprovalRequest, request["id"])
        assert row.policy_requirements["share_artifact_id"] == artifact_id
        assert row.policy_requirements["share_artifact_kind"] == kind
        assert row.status == "pending"
        assert committed.get(EventRecord, row.request_event_id).payload["approval"]["id"] == row.id


@pytest.mark.parametrize("lost", ["membership", "management"])
def test_public_token_rechecks_the_creators_current_rights(client, db, workspace, sign_in, lost):
    owner = sign_in(workspace, "file-owner")
    manager = sign_in(workspace, "share-admin", "admin")
    image = b"embedded chart"
    image_id = upload_public_file(client, workspace, owner, image, "chart.png", "image/png")
    report = f"Report\n\n![chart](/v1/files/{image_id})"
    file_id = upload_public_file(client, workspace, owner, report.encode(), "report.md", "text/markdown")
    creator = owner if lost == "membership" else manager
    token = saved(publish_file(client, workspace, file_id, creator))["link"]["token"]
    path = f"/v1/public/shares/{token}"
    assert client.get(path).status_code == 200
    assert client.get(f"{path}/content").text == "Report\n\n![chart](oa-share-asset:0)"
    asset = client.get(f"{path}/assets/0")
    assert asset.status_code == 200
    assert asset.content == image
    creator_email = "file-owner@issue.test" if lost == "membership" else "share-admin@issue.test"
    with Session(db.get_bind()) as writer:
        membership = writer.scalar(select(WorkspaceMembership).join(
            User, WorkspaceMembership.user_id == User.id,
        ).where(WorkspaceMembership.workspace_id == workspace["id"], User.email == creator_email))
        if lost == "membership":
            writer.delete(membership)
        else:
            membership.role = "member"
        writer.commit()
    for url in (path, f"{path}/content", f"{path}/assets/0"):
        assert_error(client.get(url), 404, "This link is no longer available")
    if lost == "management":
        share = route(workspace, "public-shares") + f"&kind=file&id={file_id}"
        assert client.get(share, headers=manager).status_code == 200
    with Session(db.get_bind()) as reader:
        link = reader.scalar(select(PublicShare).where(PublicShare.token == token))
        assert link.revoked_at is None


@pytest.mark.parametrize("failure", ["changed-bytes", "storage"])
def test_public_share_failure_keeps_the_approval_pending(
    integration_app, client, db, workspace, sign_in, monkeypatch, failure,
):
    owner = sign_in(workspace, "file-owner")
    file_id = upload_public_file(client, workspace, owner)
    approval_id = saved(ask_public(client, workspace, file_id))["id"]
    store = get_file_store()
    writes = []
    save = store.save

    if failure == "changed-bytes":
        with Session(db.get_bind()) as reader:
            storage_key = reader.get(FileRecord, file_id).storage_key
        file_workspace, folder, filename = storage_key.split("/", 2)
        assert store.save(file_workspace, folder, filename, b"changed report") == storage_key

    def observe_store(workspace_id, folder, filename, data):
        if folder.startswith("public-shares/"):
            writes.append(filename)
            if failure == "storage":
                raise OSError("characterization object store failure")
        return save(workspace_id, folder, filename, data)

    monkeypatch.setattr(store, "save", observe_store)
    with TestClient(integration_app, raise_server_exceptions=False) as http:
        response = decide(http, workspace, approval_id, owner)
    if failure == "changed-bytes":
        assert response.status_code == 409
        assert response.json()["detail"] == "The artifact changed after the agent asked. Reject this request and ask the agent again."
        assert writes == []
    else:
        assert response.status_code == 500
        assert len(writes) == 1
    with Session(db.get_bind()) as reader:
        row = reader.get(ApprovalRequest, approval_id)
        assert (row.status, row.resolved_by, row.resolution_event_id) == ("pending", None, None)
        assert reader.scalar(select(PublicShare.id).where(PublicShare.resource_id == file_id)) is None


@pytest.mark.parametrize("decision", ["approve", "reject", "expire", "partial"])
def test_hosted_decision_delivery_and_connector_poll_are_independent(
    client, db, workspace, sign_in, monkeypatch, decision,
):
    from app.services import hermes_agent

    owner = sign_in(workspace, "bot-owner", "owner")
    reviewer = sign_in(workspace, "first-reviewer")
    sign_in(workspace, "second-reviewer")
    ws_id = workspace["id"]
    member = db.get(WorkspaceMember, (ws_id, "agent-alpha"))
    member.owner_email = "bot-owner@issue.test"
    cfg = CloudAgentConfig(workspace_id=ws_id, agent_name="agent-alpha", provider="changbot",
                           model="changbot", api_key="test-provider-key", status="active")
    db.add(cfg)
    db.commit()
    channel = workspace["channel"]["name"]
    reference = run_reference(cfg, f"channel/{channel}", "human:bot-owner@issue.test")
    response = saved(client.post("/v1/bot-tools", json={
        "reference": reference, "tool": "workspace_request_approval",
        "args": {"kind": "external_send", "action": "Ask before sending"},
    }))
    assert response["text"].startswith("PENDING:")

    with Session(db.get_bind()) as writer:
        approval = writer.scalar(select(ApprovalRequest).where(ApprovalRequest.workspace_id == ws_id))
        approval_id = approval.id
        if decision == "expire":
            approval.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        if decision == "partial":
            approval.assignee_email = None
            approval.policy_requirements = {
                "members": ["first-reviewer@issue.test", "second-reviewer@issue.test"],
                "approved_by": [], "role_required": None, "role_approved": False,
            }
        writer.commit()

    attempts = []
    committed_at_start = []
    monkeypatch.setenv("CHANGBOT_GATEWAY_URL", "https://approval-transport.test")

    def provider(request):
        attempts.append((request.method, request.url.path, request.headers.get("Idempotency-Key")))
        if request.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={})
        assert request.method == "POST" and request.url.path.endswith("/runs")
        with Session(db.get_bind()) as reader:
            approval = reader.get(ApprovalRequest, approval_id)
            decision_post = reader.get(EventRecord, approval.resolution_event_id) if approval.resolution_event_id else None
            committed_at_start.append((approval.status, decision_post.id if decision_post else None))
        return httpx.Response(503, json={"detail": "Characterization provider unavailable"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(hermes_agent, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
        Timeout=httpx.Timeout,
    ))
    if decision == "expire":
        run_due_pass()
    else:
        resolved = saved(decide(client, workspace, approval_id, reviewer if decision == "partial" else owner,
                               "reject" if decision == "reject" else "approve"))
        assert resolved["status"] == {"approve": "approved", "reject": "rejected", "partial": "pending"}[decision]

    def poll(target=None):
        params = {"network": ws_id, "type": "workspace.message.posted"}
        if target is None:
            params["channel"] = channel
        else:
            params["target_agents"] = target
        return saved(client.get("/v1/events", headers=machine(workspace), params=params))["events"]

    agent_events = [item for item in poll("agent-alpha") if item["metadata"].get("approval_id") == approval_id]
    other_events = [item for item in poll("agent-beta") if item["metadata"].get("approval_id") == approval_id]
    starts = [(method, path, key) for method, path, key in attempts
              if method != "GET" or not path.endswith("/capabilities")]
    with Session(db.get_bind()) as reader:
        approval = reader.get(ApprovalRequest, approval_id)
        if decision == "partial":
            assert approval.resolution_event_id is None
            assert approval.policy_requirements["approved_by"] == ["first-reviewer@issue.test"]
            assert agent_events == other_events == []
            (notice,) = [item for item in poll() if item["metadata"].get("approval_id") == approval_id
                         and item["source"] == "human:first-reviewer@issue.test"]
            assert notice["payload"]["message_type"] == "approval"
            assert notice["metadata"]["target_agents"] == ["__no_response__"]
            assert starts == []
            return
        assert other_events == []
        (wake,) = agent_events
        assert wake["payload"]["approval"]["status"] == approval.status
        assert wake["metadata"]["target_agents"] == ["agent-alpha"]
        if decision == "approve":
            (method, path, key), = starts
            assert method == "POST" and path.endswith("/runs") and key == f"openagents-{wake['id']}"
            assert committed_at_start == [("approved", wake["id"])]
            assert approval.resolution_event_id == wake["id"]
        else:
            assert starts == []
            if decision == "expire":
                assert approval.status == "expired"
                assert approval.resolution_event_id is None
            else:
                assert approval.resolution_event_id == wake["id"]


def attach_private_agent(db, workspace, channel):
    ws_id = workspace["id"]
    member = db.get(WorkspaceMember, (ws_id, "agent-alpha"))
    member.owner_email = "agent-owner@issue.test"
    db.execute(delete(ResourceGrant).where(ResourceGrant.workspace_id == ws_id,
                                          ResourceGrant.resource_kind == "agent",
                                          ResourceGrant.resource_id == "agent-alpha"))
    channel_id = db.scalar(select(Channel.id).where(Channel.workspace_id == ws_id, Channel.name == channel))
    db.add_all([ChannelMember(channel_id=channel_id, agent_name="agent-alpha"),
                ChannelHumanMember(channel_id=channel_id, user_email="agent-owner@issue.test"),
                ChannelHumanMember(channel_id=channel_id, user_email="requester@issue.test")])
    db.commit()
    return channel_id


@pytest.mark.parametrize("changed", ["mode", "owner", "membership"])
def test_room_consent_is_not_a_direct_grant_and_is_read_again_when_releasing(
    client, db, workspace, sign_in, changed,
):
    owner = sign_in(workspace, "agent-owner")
    requester = sign_in(workspace, "requester")
    admin = sign_in(workspace, "other-admin", "admin")
    ws_id = workspace["id"]
    channel = room(db, workspace, "approval-consent")
    channel_id = attach_private_agent(db, workspace, channel)

    grant = "/v1/agents/agent-alpha/grants"
    grant_body = {"network": ws_id, "email": "requester@issue.test"}
    assert_error(client.post(grant, headers=admin, json=grant_body),
                 403, "Only the agent's owner or an admin can share it")
    setting = f"/v1/channels/{channel}/my-agent-sharing"
    assert saved(client.patch(setting, headers=owner, json={"network": ws_id, "mode": "approval"})) == {
        "enabled": False, "mode": "approval",
    }
    discovery = saved(client.get(route(workspace, "discover"), headers=machine(workspace)))
    assert next(row for row in discovery["agents"] if row["address"] == "openagents:agent-alpha")["is_shared"] is True
    request = "/v1/agents/agent-alpha/requests"
    request_body = {"network": ws_id, "content": "Review the report"}
    assert_error(client.post(request, headers=requester, json=request_body), 403,
                 "You do not have access to this agent")
    roster = saved(client.get(route(workspace, f"channels/{channel}/participants"), headers=requester))
    assert any(item.get("agent_name") == "agent-alpha" and item["request_access"] == "approval"
               for item in roster["agents"])
    held = saved(client.post("/v1/events", headers=requester, json={
        "network": ws_id, "type": "workspace.message.posted", "source": "human:agent-owner@issue.test",
        "target": f"channel/{channel}", "payload": {"content": "@agent-alpha Review the report"},
    }))
    assert held["source"] == "human:requester@issue.test"
    assert held["metadata"]["target_agents"] == ["__no_response__"]
    with Session(db.get_bind()) as reader:
        approval = reader.scalar(select(ApprovalRequest).where(ApprovalRequest.kind == "thread_agent_request"))
        assert approval.policy_requirements["trigger_event_id"] == held["id"]
        assert reader.get(EventRecord, approval.request_event_id).payload["message_type"] == "approval"
        approval_id = approval.id
    if changed == "mode":
        assert saved(client.patch(setting, headers=owner, json={"network": ws_id, "enabled": False})) == {
            "enabled": False, "mode": "no",
        }
    else:
        with Session(db.get_bind()) as writer:
            if changed == "owner":
                writer.get(WorkspaceMember, (ws_id, "agent-alpha")).owner_email = "other-admin@issue.test"
            else:
                writer.delete(writer.get(ChannelHumanMember, (channel_id, "requester@issue.test")))
            writer.commit()
    refused = decide(client, workspace, approval_id, owner)
    assert refused.status_code == 403
    assert refused.json()["detail"] == "Agent sharing changed; this request can no longer start."
    with Session(db.get_bind()) as reader:
        assert reader.get(ApprovalRequest, approval_id).status == "pending"
        assert reader.get(ApprovalRequest, approval_id).resolution_event_id is None
        assert reader.get(EventRecord, held["id"]).metadata_["target_agents"] == ["__no_response__"]

    if changed == "mode":
        assert saved(client.post(grant, headers=owner, json=grant_body)) == {
            "granted": True, "email": "requester@issue.test",
        }
        assert saved(client.post(grant, headers=owner, json=grant_body))["already_granted"] is True
        assert client.post(request, headers=requester, json=request_body).status_code == 200


def test_issue_only_sharing_marks_discovery_but_does_not_grant_direct_use(client, db, workspace, sign_in):
    owner = sign_in(workspace, "agent-owner")
    requester = sign_in(workspace, "requester")
    attach_private_agent(db, workspace, room(db, workspace, "no-room-consent"))
    issue = saved(client.post(route(workspace, "issues"), headers=owner, json={"title": "Review report"}))
    issue_path = f"issues/{issue['id']}"
    saved(client.post(route(workspace, f"{issue_path}/participants"), headers=owner, json={"participants": [
        {"kind": "agent", "id": "agent-alpha"}, {"kind": "human", "id": "requester@issue.test"},
    ]}))

    def discover():
        agents = saved(client.get(route(workspace, "discover"), headers=machine(workspace)))["agents"]
        return next(row for row in agents if row["address"] == "openagents:agent-alpha")

    assert discover()["is_shared"] is False
    assert saved(client.patch(route(workspace, f"{issue_path}/my-agent-sharing"), headers=owner,
                              json={"mode": "approval"})) == {"mode": "approval"}
    assert discover()["is_shared"] is True
    directory = saved(client.get(route(workspace, "agents/directory"), headers=requester))["agents"]
    assert "agent-alpha" not in {row["agent_name"] for row in directory}
    assert_error(client.post(route(workspace, "agents/agent-alpha/pin"), headers=requester),
                 403, "You do not have access to this agent")
    assert_error(client.post("/v1/agents/agent-alpha/requests", headers=requester,
                             json={"network": workspace["id"], "content": "Review the report"}),
                 403, "You do not have access to this agent")
    saved(client.post(route(workspace, f"{issue_path}/comments"), headers=requester,
                      json={"content": "@agent-alpha Review the report"}))
    with Session(db.get_bind()) as reader:
        held, = reader.scalars(select(ApprovalRequest).where(ApprovalRequest.kind == "issue_agent_request")).all()
        assert (held.status, held.requested_by, held.assignee_email) == (
            "pending", "agent-alpha", "agent-owner@issue.test",
        )


def test_direct_grant_is_owner_managed_and_revocation_stops_new_starts(client, db, workspace, sign_in):
    owner = sign_in(workspace, "agent-owner")
    requester = sign_in(workspace, "requester")
    admin = sign_in(workspace, "other-admin", "admin")
    attach_private_agent(db, workspace, room(db, workspace, "direct-agent-access"))
    ws_id = workspace["id"]
    grants = "agents/agent-alpha/grants"
    email = "requester@issue.test"

    assert_error(client.get(route(workspace, grants), headers=admin), 403,
                 "Only the agent's owner or an admin can see who it is shared with")
    assert saved(client.post(f"/v1/{grants}", headers=owner,
                             json={"network": ws_id, "email": email})) == {"granted": True, "email": email}
    grant, = saved(client.get(route(workspace, grants), headers=owner))["grants"]
    assert grant["email"] == email
    assert grant["rights"] == ["read", "act"]

    def start():
        return client.post("/v1/agents/agent-alpha/requests", headers=requester,
                           json={"network": ws_id, "content": "Review the report"})

    started = saved(start())
    revoke = route(workspace, f"{grants}/{email}")
    assert_error(client.delete(revoke, headers=admin), 403,
                 "Only the agent's owner or an admin can revoke access")
    assert saved(client.delete(revoke, headers=owner)) == {"revoked": True, "email": email}
    assert saved(client.get(route(workspace, grants), headers=owner))["grants"] == []
    rooms = select(Channel.name).where(Channel.workspace_id == ws_id)
    with Session(db.get_bind()) as reader:
        rooms_before_refusal = set(reader.scalars(rooms))
    assert_error(start(), 403, "You do not have access to this agent")

    with Session(db.get_bind()) as reader:
        assert reader.get(ResourceGrant, grant["id"]).revoked_at is not None
        assert set(reader.scalars(rooms)) == rooms_before_refusal
        channel = reader.scalars(select(Channel).where(
            Channel.workspace_id == ws_id, Channel.name == started["channel"],
        )).one()
        assert (channel.visibility, channel.owner_email) == ("private", email)
        kickoff = reader.get(EventRecord, started["message_id"])
        assert kickoff.payload["content"] == "@agent-alpha Review the report"
        assert kickoff.metadata_["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize("enabled, request_access", [(True, "yes"), (False, "no")])
def test_legacy_room_sharing_boolean_grants_room_access_and_generic_act(
    client, db, workspace, sign_in, enabled, request_access,
):
    owner = sign_in(workspace, "agent-owner")
    requester = sign_in(workspace, "requester")
    channel = room(db, workspace, "legacy-sharing")
    channel_id = attach_private_agent(db, workspace, channel)
    setting = f"/v1/channels/{channel}/my-agent-sharing"
    assert saved(client.patch(setting, headers=owner, json={
        "network": workspace["id"], "enabled": enabled,
    })) == {"enabled": enabled, "mode": request_access}
    with Session(db.get_bind()) as writer:
        stored = writer.get(ChannelAgentSharing, (channel_id, "agent-owner@issue.test"))
        assert (stored.enabled, stored.mode) == (enabled, request_access)
        if enabled:
            # An old boolean-only row still grants room access.
            stored.mode = "no"
            writer.commit()
    roster = saved(client.get(route(workspace, f"channels/{channel}/participants"), headers=requester))["agents"]
    assert next(row for row in roster if row["agent_name"] == "agent-alpha")["request_access"] == request_access
    directory = saved(client.get(route(workspace, "agents/directory"), headers=requester))["agents"]
    assert ("agent-alpha" in {row["agent_name"] for row in directory}) is enabled
    pin = client.post(route(workspace, "agents/agent-alpha/pin"), headers=requester)
    if enabled:
        assert saved(pin) == {"pinned": True, "agent_name": "agent-alpha"}
    else:
        assert_error(pin, 403, "You do not have access to this agent")
    with Session(db.get_bind()) as reader:
        pinned = reader.get(AgentPin, (workspace["id"], "requester@issue.test", "agent-alpha"))
        assert (pinned is not None) is enabled
    assert_error(client.post("/v1/agents/agent-alpha/requests", headers=requester,
                             json={"network": workspace["id"], "content": "Check the report"}),
                 403, "You do not have access to this agent")
    if enabled:
        with Session(db.get_bind()) as writer:
            writer.delete(writer.get(ChannelHumanMember, (channel_id, "requester@issue.test")))
            writer.commit()
        directory = saved(client.get(route(workspace, "agents/directory"), headers=requester))["agents"]
        assert "agent-alpha" not in {row["agent_name"] for row in directory}
        assert_error(client.post(route(workspace, "agents/agent-alpha/pin"), headers=requester),
                     403, "You do not have access to this agent")


@pytest.mark.parametrize("kind", ["agent", "channel"])
def test_sharing_with_a_nonmember_creates_a_targeted_invite(client, db, workspace, sign_in, monkeypatch, kind):
    from app.config import config
    from app.firebase_auth import mint_workspace_session

    monkeypatch.setattr(config, "RESEND_API_KEY", "")
    owner = sign_in(workspace, "agent-owner")
    channel = room(db, workspace, "target-invite", visibility="private", owner="agent-owner@issue.test")
    channel_id = attach_private_agent(db, workspace, channel)
    path, flag = (("agents/agent-alpha/grants", "granted") if kind == "agent"
                  else (f"channels/{channel}/participants", "added"))
    result = saved(client.post(f"/v1/{path}", headers=owner, json={
        "network": workspace["id"], "email": "new-person@issue.test", "note": "Review the report",
    }))
    assert result[flag] is False and result["invited"] is True
    assert result["email"] == "new-person@issue.test"
    assert result["invite_token"] in result["invite_url"]
    with Session(db.get_bind()) as reader:
        invite = reader.scalar(select(WorkspaceInvite).where(WorkspaceInvite.token == result["invite_token"]))
        assert (invite.email, invite.role, invite.target_kind, invite.note) == (
            "new-person@issue.test", "member", kind, "Review the report",
        )
        assert invite.target_id == ("agent-alpha" if kind == "agent" else channel)
        assert reader.get(ChannelHumanMember, (channel_id, invite.email)) is None
        assert reader.scalar(select(ResourceGrant.id).where(ResourceGrant.grantee_id == invite.email)) is None

    endpoint = f"/v1/invites/{result['invite_token']}/accept"
    assert_error(client.post(endpoint, headers=owner), 403, "This invite was issued for a different email address")
    email = "new-person@issue.test"
    bearer, _ = mint_workspace_session({"email": email, "display_name": "New person", "email_verified": True})
    accepted = saved(client.post(endpoint, headers={"Authorization": f"Bearer {bearer}"}))
    assert accepted["workspaceId"] == workspace["id"] and accepted["role"] == "member"
    assert accepted["redirect"] == ("#?agent=agent-alpha" if kind == "agent" else f"#?thread={channel}")
    with Session(db.get_bind()) as reader:
        person = reader.scalar(select(User).where(User.email == email))
        assert reader.get(WorkspaceMembership, (workspace["id"], person.id)).role == "member"
        invite = reader.scalar(select(WorkspaceInvite).where(WorkspaceInvite.token == result["invite_token"]))
        assert invite.accepted_by == email and invite.accepted_at is not None
        participant = reader.get(ChannelHumanMember, (channel_id, email))
        grant = reader.scalar(select(ResourceGrant).where(ResourceGrant.grantee_id == email))
        if kind == "agent":
            assert participant is None
            assert (grant.resource_kind, grant.resource_id, set(grant.rights)) == ("agent", "agent-alpha", {"read", "act"})
        else:
            assert participant is not None and grant is None


def test_legacy_agent_visibility_writes_cannot_override_agent_grants(client, db, workspace, sign_in):
    owner = sign_in(workspace, "agent-owner")
    ws_id = workspace["id"]
    db.get(WorkspaceMember, (ws_id, "agent-alpha")).owner_email = "agent-owner@issue.test"
    db.commit()
    endpoint = f"/v1/workspaces/{ws_id}/members/agent-alpha"

    def visibility():
        directory = saved(client.get(route(workspace, "agents/directory"), headers=owner))["agents"]
        return next(row["visibility"] for row in directory if row["agent_name"] == "agent-alpha")

    assert visibility() == "team"
    saved(client.patch(endpoint, headers=owner, json={"visibility": "personal"}))
    assert visibility() == "team"
    db.execute(delete(ResourceGrant).where(ResourceGrant.workspace_id == ws_id, ResourceGrant.resource_kind == "agent",
                                          ResourceGrant.resource_id == "agent-alpha"))
    db.commit()
    assert visibility() == "personal"
    saved(client.patch(endpoint, headers=owner, json={"visibility": "team"}))
    assert visibility() == "personal"


def test_built_in_personal_agent_is_discoverable_but_cannot_be_shared_or_started_in_a_room(
    client, db, workspace, sign_in,
):
    requester = sign_in(workspace, "requester")
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="yumi", agent_type="cloud:openagents",
                           owner_email="requester@issue.test"))
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="yumi", provider="openagents", model="yumi",
                           api_key="test-personal-assistant", status="disabled"))
    db.commit()
    directory = saved(client.get(route(workspace, "agents/directory"), headers=requester))["agents"]
    assert "yumi" in {row["agent_name"] for row in directory}
    for path, body in (("grants", {"email": "other@issue.test"}), ("requests", {"content": "Review"})):
        response = client.post(f"/v1/agents/yumi/{path}", headers=requester,
                               json={"network": workspace["id"], **body})
        assert response.status_code == 403
        assert response.json()["detail"] == "Yumi is your personal assistant. Open a direct conversation with Yumi instead."


def test_one_room_post_can_allow_hold_and_deny_different_recipients(client, db, workspace, sign_in):
    owner = sign_in(workspace, "agent-owner")
    requester = sign_in(workspace, "requester")
    sign_in(workspace, "denied-owner")
    channel = room(db, workspace, "mixed-recipients")
    channel_id = attach_private_agent(db, workspace, channel)
    for name, email in (("allowed-agent", "requester@issue.test"), ("denied-agent", "denied-owner@issue.test")):
        db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name=name, owner_email=email, status="online"))
        db.add(ChannelMember(channel_id=channel_id, agent_name=name))
    db.commit()
    saved(client.patch(f"/v1/channels/{channel}/my-agent-sharing", headers=owner,
                       json={"network": workspace["id"], "mode": "approval"}))

    original = saved(client.post("/v1/events", headers=requester, json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": "human:declared",
        "target": f"channel/{channel}",
        "payload": {"content": "@allowed-agent @agent-alpha @denied-agent Review the report"},
    }))
    assert original["metadata"]["target_agents"] == ["allowed-agent"]
    with Session(db.get_bind()) as reader:
        assert reader.get(EventRecord, original["id"]).metadata_["target_agents"] == ["allowed-agent"]
        held, = reader.scalars(select(ApprovalRequest)).all()
        assert (held.kind, held.status, held.requested_by, held.assignee_email) == (
            "thread_agent_request", "pending", "agent-alpha", "agent-owner@issue.test",
        )
        assert held.policy_requirements["trigger_event_id"] == original["id"]
        assert reader.get(EventRecord, held.request_event_id).payload["message_type"] == "approval"
        rows = reader.scalars(select(EventRecord).where(EventRecord.target == f"channel/{channel}",
                                                       EventRecord.source == "system:workspace")).all()
        denial, = [row for row in rows if "denied-agent" in row.payload.get("content", "")]
        assert "denied-owner" in denial.payload["content"].lower()
        assert denial.metadata_["target_agents"] == ["__no_response__"]


def test_service_refuses_an_agent_grantee_and_rechecks_service_access_on_release(client, db, workspace, sign_in):
    owner = sign_in(workspace, "service-owner")
    requester = sign_in(workspace, "requester")
    ws_id = workspace["id"]
    db.get(WorkspaceMember, (ws_id, "agent-alpha")).owner_email = "service-owner@issue.test"
    db.add(ResourceGrant(workspace_id=ws_id, resource_kind="agent", resource_id="agent-alpha",
                         grantee_kind="human", grantee_id="requester@issue.test", rights=["read", "act"],
                         granted_by="human:service-owner@issue.test"))
    db.commit()
    service = saved(client.post(route(workspace, "services"), headers=owner, json={
        "agent_name": "agent-alpha", "name": "Review reports", "request_approver_email": "service-owner@issue.test",
    }))
    start = route(workspace, f"services/{service['id']}/requests")
    body = {"content": "Review the report"}
    denied = client.post(start, headers=requester, json=body)
    assert (denied.status_code, denied.json()["detail"]) == (403, "You do not have access to this service")
    with Session(db.get_bind()) as writer:
        assert writer.scalar(select(Channel.id).where(Channel.service_id == service["id"])) is None
        assert writer.scalars(select(ApprovalRequest)).all() == []
        grant = ResourceGrant(workspace_id=ws_id, resource_kind="service", resource_id=service["id"],
                              grantee_kind="human", grantee_id="requester@issue.test", rights=["act"],
                              granted_by="human:service-owner@issue.test")
        writer.add(grant)
        writer.commit()
        grant_id = grant.id
    started = saved(client.post(start, headers=requester, json=body))
    with Session(db.get_bind()) as writer:
        held, = writer.scalars(select(ApprovalRequest)).all()
        assert (held.status, held.channel_name) == ("pending", started["channel"])
        approval_id = held.id
        writer.get(ResourceGrant, grant_id).revoked_at = datetime.now(timezone.utc)
        writer.commit()
    refused = decide(client, workspace, approval_id, owner)
    assert (refused.status_code, refused.json()["detail"]) == (403, "Service access was revoked; request cannot start")
    with Session(db.get_bind()) as reader:
        row = reader.get(ApprovalRequest, approval_id)
        assert (row.status, row.resolution_event_id) == ("pending", None)
        original = reader.get(EventRecord, row.policy_requirements["trigger_event_id"])
        assert original.metadata_["target_agents"] == ["__no_response__"]


def test_service_grant_controls_service_listing_without_revealing_backing_agent(client, db, workspace, sign_in):
    owner = sign_in(workspace, "service-owner")
    requester = sign_in(workspace, "requester")
    ws_id = workspace["id"]
    db.get(WorkspaceMember, (ws_id, "agent-alpha")).owner_email = "service-owner@issue.test"
    db.execute(delete(ResourceGrant).where(ResourceGrant.workspace_id == ws_id,
                                          ResourceGrant.resource_kind == "agent",
                                          ResourceGrant.resource_id == "agent-alpha"))
    db.commit()
    path = route(workspace, "services")
    service = saved(client.post(path, headers=owner, json={
        "agent_name": "agent-alpha", "name": "Review reports", "instructions": "Check the sources",
    }))
    assert service["can_manage"] is True and service["instructions"] == "Check the sources"
    assert saved(client.get(path, headers=requester)) == []
    grant = saved(client.post("/v1/grants", headers=owner, json={
        "network": ws_id, "resource_kind": "service", "resource_id": service["id"],
        "grantee_kind": "human", "grantee_id": "requester@issue.test", "rights": ["act"],
    }))
    visible, = saved(client.get(path, headers=requester))
    assert visible["id"] == service["id"]
    assert visible["can_manage"] is False
    assert "instructions" not in visible
    directory = saved(client.get(route(workspace, "agents/directory"), headers=requester))["agents"]
    assert "agent-alpha" not in {agent["agent_name"] for agent in directory}

    assert client.delete(route(workspace, f"grants/{grant['id']}"), headers=owner).status_code == 200
    assert saved(client.get(path, headers=requester)) == []
    with Session(db.get_bind()) as reader:
        assert reader.get(ResourceGrant, grant["id"]).revoked_at is not None


@pytest.mark.parametrize("kind", ["agent", "service"])
def test_grant_manager_refusal_precedes_grantee_validation_and_deleted_resource_requires_admin(
    client, db, workspace, sign_in, kind,
):
    from app.models import AgentService

    owner = sign_in(workspace, "agent-owner")
    member = sign_in(workspace, "requester")
    admin = sign_in(workspace, "other-admin", "admin")
    ws_id = workspace["id"]
    channel = room(db, workspace, "grant-authority")
    attach_private_agent(db, workspace, channel)
    resource_id = "agent-alpha"
    title = "Alpha reviewer"
    agent = db.get(WorkspaceMember, (ws_id, resource_id))
    agent.display_name = title
    agent.example_requests = ["Check the report"]
    db.commit()
    if kind == "service":
        resource_id = saved(client.post(route(workspace, "services"), headers=owner, json={
            "agent_name": "agent-alpha", "name": "Review reports",
        }))["id"]
        title = resource_id
    query = {"network": ws_id, "resource_kind": kind, "resource_id": resource_id}
    invalid = {**query, "grantee_kind": "other", "grantee_id": "???", "rights": ["invalid"]}
    manager_error = "Only the owner, an admin, or someone with the share right can manage access"
    preview_path = "/v1/grants/preview"
    invalid_preview = {**query, "grantee_kind": "other", "grantee_id": "???"}
    assert_error(client.get(preview_path, params={**invalid_preview, "resource_id": "not-here"}, headers=member),
                 404, f"{kind} not found")
    assert_error(client.get(preview_path, params=invalid_preview, headers=member), 403, manager_error)
    assert_error(client.get(preview_path, params=invalid_preview, headers=owner), 400,
                 "grantee_kind must be one of human, agent, group")
    items = [{"kind": kind, "id": resource_id, "title": title}]
    if kind == "agent":
        items.append({"kind": "example_request", "id": f"{resource_id}#0", "title": "Check the report"})
    preview = {"resource_kind": kind, "resource_id": resource_id, "title": title, "items": items}
    assert saved(client.get(preview_path, params={**query, "grantee_kind": "other"}, headers=owner)) == preview
    grantee = {"grantee_kind": "human", "grantee_id": " REQUESTER@issue.test "}
    assert saved(client.get(preview_path, params={**query, **grantee}, headers=owner)) == {
        **preview, "grantee": {"kind": "human", "id": "requester@issue.test", "label": "Requester"},
    }
    assert_error(client.get("/v1/grants", params=query, headers=member), 403, manager_error)
    assert_error(client.post("/v1/grants", headers=member, json=invalid), 403, manager_error)
    assert_error(client.post("/v1/grants", headers=owner, json=invalid), 400,
                 "grantee_kind must be one of human, agent, group")
    grant = saved(client.post("/v1/grants", headers=owner, json={
        **query, "grantee_kind": "human", "grantee_id": "requester@issue.test", "rights": ["read"],
    }))
    path = route(workspace, f"grants/{grant['id']}")
    assert_error(client.delete(path, headers=member), 403, manager_error)
    with Session(db.get_bind()) as writer:
        if kind == "agent":
            writer.get(WorkspaceMember, (ws_id, resource_id)).status = "removed"
        else:
            writer.delete(writer.get(AgentService, resource_id))
        writer.commit()
    assert_error(client.delete(path, headers=owner), 403, "Only an admin can revoke a grant on a deleted resource")
    with Session(db.get_bind()) as reader:
        assert reader.get(ResourceGrant, grant["id"]).revoked_at is None
    assert saved(client.delete(path, headers=admin)) == {
        "revoked": True, "id": grant["id"], "already_revoked": False,
    }
    with Session(db.get_bind()) as reader:
        assert reader.get(ResourceGrant, grant["id"]).revoked_at is not None


def test_routing_choice_rechecks_sender_and_current_agent_rights(client, db, workspace, sign_in, monkeypatch):
    from app.config import config

    monkeypatch.setattr(config, "ROUTER_LLM_ENABLED", False)
    sender = sign_in(workspace, "agent-owner")
    other = sign_in(workspace, "requester", "admin")
    channel = room(db, workspace, "choice-authority", visibility="private", owner="agent-owner@issue.test")
    channel_id = attach_private_agent(db, workspace, channel)
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta", status="online",
                           owner_email="agent-owner@issue.test"))
    db.add(ChannelMember(channel_id=channel_id, agent_name="agent-beta"))
    db.commit()
    post = saved(client.post("/v1/events", headers=sender, json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": "human:spoof",
        "target": f"channel/{channel}", "payload": {"content": "Review the report"},
        "metadata": {"routing_choice": {"requester_email": "requester@issue.test", "candidates": ["spoof"]}},
    }))
    choice = post["metadata"]["routing_choice"]
    assert choice["status"] == "pending" and choice["requester_email"] == "agent-owner@issue.test"
    assert set(choice["candidates"]) == {"agent-alpha", "agent-beta"}
    path = route(workspace, f"events/{post['id']}/routing")
    refused = client.post(path, headers=other, json={"agent": "agent-beta"})
    assert (refused.status_code, refused.json()["detail"]) == (403, "Only the message sender can choose an agent")
    with Session(db.get_bind()) as writer:
        writer.get(WorkspaceMember, (workspace["id"], "agent-beta")).owner_email = "requester@issue.test"
        writer.commit()
    refused = client.post(path, headers=sender, json={"agent": "agent-beta"})
    assert (refused.status_code, refused.json()["detail"]) == (
        403, "This agent is no longer available to you in this thread",
    )
    with Session(db.get_bind()) as reader:
        assert reader.get(EventRecord, post["id"]).metadata_["routing_choice"] == choice
        assert reader.scalar(select(EventRecord.id).where(
            EventRecord.metadata_["routing_assignment"]["message_id"].as_string() == post["id"],
        )) is None
    assigned = saved(client.post(path, headers=sender, json={"agent": "agent-alpha"}))
    assert assigned == saved(client.post(path, headers=sender, json={"agent": "agent-alpha"}))
    with Session(db.get_bind()) as reader:
        event, = reader.scalars(select(EventRecord).where(
            EventRecord.metadata_["routing_assignment"]["message_id"].as_string() == post["id"],
        )).all()
        assert event.id == assigned["assignment_event_id"]
        assert event.metadata_["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize("thread_only, changed", [
    (False, None), (True, None), (False, "owner"), (True, "membership"),
])
def test_agent_access_requests_keep_distinct_grant_scopes_and_no_deadline(
    client, db, workspace, sign_in, monkeypatch, thread_only, changed,
):
    from app.config import config

    owner = sign_in(workspace, "agent-owner")
    requester = sign_in(workspace, "requester")
    admin = sign_in(workspace, "other-admin", "admin")
    ws_id = workspace["id"]
    channel = room(db, workspace, "access-consent")
    channel_id = attach_private_agent(db, workspace, channel)
    resource = f"/v1/channels/{channel}/agents/agent-alpha"
    body = {"network": ws_id}
    if thread_only:
        monkeypatch.setattr(config, "THREAD_AGENT_ACCESS_ENABLED", False)
        assert_error(client.post(f"{resource}/thread-access-requests", headers=requester, json=body),
                     403, "Thread access requests are not enabled yet")
        monkeypatch.setattr(config, "THREAD_AGENT_ACCESS_ENABLED", True)
    path = f"{resource}/" + ("thread-access-requests" if thread_only else "sharing-requests")
    assert_error(client.post(path, headers=machine(workspace), json=body),
                 403, "Sign in to request agent sharing")
    requested = saved(client.post(path, headers=requester, json=body))
    assert requested["status"] == "pending"
    assert saved(client.post(path, headers=requester, json=body))["id"] == requested["id"]
    assert decide(client, workspace, requested["id"], admin).status_code == 403
    with Session(db.get_bind()) as reader:
        row = reader.get(ApprovalRequest, requested["id"])
        assert row.assignee_email == "agent-owner@issue.test"
        assert row.expires_at is None
        assert row.policy_requirements["share_scope"] == ("thread" if thread_only else "direct")
    if changed:
        with Session(db.get_bind()) as writer:
            if changed == "owner":
                writer.get(WorkspaceMember, (ws_id, "agent-alpha")).owner_email = "other-admin@issue.test"
            else:
                membership = writer.scalar(select(WorkspaceMembership).join(User).where(
                    WorkspaceMembership.workspace_id == ws_id, User.email == "requester@issue.test",
                ))
                writer.delete(membership)
            writer.commit()
        refused = decide(client, workspace, requested["id"], owner)
        assert refused.status_code == 403
        assert refused.json()["detail"] == "Ownership or thread membership changed; request sharing again"
        with Session(db.get_bind()) as reader:
            row = reader.get(ApprovalRequest, requested["id"])
            assert (row.status, row.resolved_by, row.resolution_event_id) == ("pending", None, None)
            assert reader.scalar(select(EventRecord.id).where(
                EventRecord.metadata_["approval_id"].as_string() == row.id, EventRecord.id != row.request_event_id,
            )) is None
            assert reader.scalar(select(ResourceGrant.id).where(
                ResourceGrant.workspace_id == ws_id, ResourceGrant.grantee_id == "requester@issue.test",
            )) is None
        return
    assert saved(decide(client, workspace, requested["id"], owner))["status"] == "approved"

    with Session(db.get_bind()) as reader:
        grant = reader.scalar(select(ResourceGrant).where(ResourceGrant.workspace_id == ws_id,
                                                         ResourceGrant.grantee_id == "requester@issue.test"))
        assert grant.resource_kind == ("thread_agent" if thread_only else "agent")
        assert grant.resource_id == (f"{channel_id}:agent-alpha" if thread_only else "agent-alpha")
        assert set(grant.rights) == {"read", "act"}
    direct = client.post("/v1/agents/agent-alpha/requests", headers=requester,
                         json={"network": ws_id, "content": "Open a direct work room"})
    assert direct.status_code == (403 if thread_only else 200)


@pytest.mark.parametrize("thread_only", [False, True], ids=["direct", "thread"])
@pytest.mark.parametrize("decision, status", [("approve", "approved"), ("reject", "rejected")])
def test_consent_request_and_decision_card_payloads(
    client, db, workspace, sign_in, monkeypatch, thread_only, decision, status,
):
    from app.config import config

    owner = sign_in(workspace, "agent-owner")
    requester = sign_in(workspace, "requester")
    channel = room(db, workspace, "consent-card")
    attach_private_agent(db, workspace, channel)
    monkeypatch.setattr(config, "THREAD_AGENT_ACCESS_ENABLED", True)
    kind = "thread-access-requests" if thread_only else "sharing-requests"
    request = saved(client.post(f"/v1/channels/{channel}/agents/agent-alpha/{kind}",
                                headers=requester, json={"network": workspace["id"]}))
    assert saved(decide(client, workspace, request["id"], owner, decision))["status"] == status

    with Session(db.get_bind()) as reader:
        approval = reader.get(ApprovalRequest, request["id"])
        request_event = reader.get(EventRecord, approval.request_event_id)
        decision_event = reader.get(EventRecord, approval.resolution_event_id)
        assert request_event.payload["sender_email"] == "requester@issue.test"
        assert decision_event.source == "human:agent-owner@issue.test"
        assert set(decision_event.payload) == {"content", "message_type", "sender_type", "sender_name", "approval"}
        assert decision_event.payload["message_type"] == "approval"
        assert decision_event.payload["sender_type"] == "human"
        assert decision_event.payload["approval"]["status"] == status


def test_policy_replacement_keeps_actor_and_scope_precedence(client, db, workspace, sign_in):
    from app.models import ApprovalPolicy

    admin = sign_in(workspace, "policy-admin", "admin")
    viewer = sign_in(workspace, "policy-viewer", "viewer")
    body = {"network": workspace["id"], "rules": [{"kind": "external_send", "policy": "allow"}]}
    assert_error(client.put("/v1/approval-policy", headers={**viewer, **machine(workspace)}, json=body),
                 403, "Admin role required")
    assert saved(client.put("/v1/approval-policy", headers=admin, json=body))["scope"] == "*"
    channel = room(db, workspace, "stricter-policy")
    override = {"network": workspace["id"], "channel": channel,
                "rules": [{"kind": "external_send", "policy": "block"}]}
    assert saved(client.put("/v1/approval-policy", headers=admin, json=override))["scope"] == channel
    assert saved(ask(client, workspace))["status"] == "approved"
    assert saved(ask(client, workspace, channel=channel))["status"] == "rejected"
    assert saved(client.get("/v1/approval-policy", headers=viewer,
                            params={"network": workspace["id"], "channel": channel}))["scope"] == channel
    with Session(db.get_bind()) as reader:
        rows = reader.scalars(select(ApprovalPolicy).where(ApprovalPolicy.workspace_id == workspace["id"])).all()
        assert len(rows) == 2
        assert {row.updated_by for row in rows} == {"policy-admin@issue.test"}


def test_policy_replacement_refuses_workspace_then_admin_then_invalid_rules(client, workspace, sign_in):
    viewer = sign_in(workspace, "invalid-policy-viewer", "viewer")
    admin = sign_in(workspace, "invalid-policy-admin", "admin")
    invalid = {"network": workspace["id"], "rules": [{"kind": "unknown", "policy": "allow"}]}
    assert_error(client.put("/v1/approval-policy", headers=viewer, json=invalid | {"network": "missing"}),
                 404, "Network not found")
    assert_error(client.put("/v1/approval-policy", headers=viewer, json=invalid), 403, "Admin role required")
    assert_error(client.put("/v1/approval-policy", headers=admin, json=invalid), 400, "Unknown action kind")


def test_badge_counts_distinct_pending_approvals_across_workspaces_even_for_read_notices(
    client, db, workspace, sign_in, monkeypatch,
):
    from app.services import push

    headers = sign_in(workspace, "badge-reviewer")
    email = "badge-reviewer@issue.test"
    other = saved(client.post("/v1/workspaces", json={"name": "Second badge workspace", "agent_name": "badge-bot"}))
    other_id = other["workspaceId"]
    approvals = [ApprovalRequest(workspace_id=wid, channel_name="general", requested_by="badge-bot",
                                 kind="external_send", action="Send", required_role="any", status="pending")
                 for wid in (workspace["id"], other_id)]
    db.add_all(approvals)
    db.flush()
    for approval in approvals:
        db.add(NotificationRecord(workspace_id=approval.workspace_id, title="Request", message="Waiting",
                                  created_by="badge-bot", kind="approval", action_ref=approval.id,
                                  recipient_email=email, status="dismissed", is_read=True))
    db.add(NotificationRecord(workspace_id=other_id, title="Duplicate", message="Waiting",
                              created_by="badge-bot", kind="approval", action_ref=approvals[1].id,
                              recipient_email=email))
    db.add(NotificationRecord(workspace_id=other_id, title="Message", message="Hello",
                              created_by="human:author@issue.test", kind="dm", recipient_email=email))
    db.commit()

    assert saved(client.get("/v1/account/badge", headers=headers)) == {"count": 3}

    sent = []

    def send_apns(tokens, alert, data, badge=None):
        sent.append((tokens, badge))
        return [], []

    monkeypatch.setattr(push.apns_client, "send_push", send_apns)
    device = SimpleNamespace(device_type=push.APNS_DEVICE_TYPE, fcm_token="badge-device", user_email=email)
    push.send_to_devices([device], push.PushAlert(title="Review", body="Waiting", thread_id=None), {}, db=db)
    assert sent == [(["badge-device"], 3)]
