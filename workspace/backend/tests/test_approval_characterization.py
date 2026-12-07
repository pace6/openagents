"""Wire and storage pins for v80 Approval and Sharing with real credentials."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import (
    ApprovalRequest, Channel, ChannelHumanMember, ChannelMember, CloudAgentConfig, EventRecord, FileRecord, Node,
    NotificationRecord, PublicShare, ResourceGrant, Workspace, WorkspaceMember,
)
from app.services.bot_issues import run_reference
from app.storage import get_file_store
from tests.approval_helpers import ask, ask_public, decide, upload_public_file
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
    assert saved(client.patch(f"/v1/notifications/{notice_id}/read", headers=outsider))["is_read"] is True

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
    sign_in(workspace, "room-owner")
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


def test_a_guest_link_grants_no_workspace_approval_credentials(client, workspace):
    jam = published_share(client)
    token = share_token(jam)
    guest = join_share_guest(client, token)
    headers = {"X-Guest-Session": guest["session"]}
    assert client.get(f"/v1/guest-links/public/{token}", headers=headers).status_code == 200
    assert_error(client.get(route(workspace, "approvals"), headers=headers), 401, "Invalid credentials")
    assert_error(ask(client, workspace, headers=headers), 401, "Invalid credentials")
    assert_error(client.get(route(workspace, "notifications"), headers=headers), 401, "Invalid credentials")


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

    starts = []
    monkeypatch.setenv("CHANGBOT_GATEWAY_URL", "https://approval-transport.test")

    def provider(request):
        if request.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={})
        assert request.method == "POST" and request.url.path.endswith("/runs")
        with Session(db.get_bind()) as reader:
            approval = reader.get(ApprovalRequest, approval_id)
            decision_post = reader.get(EventRecord, approval.resolution_event_id)
            starts.append((approval.status, decision_post.id, request.headers.get("Idempotency-Key")))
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

    def poll(target):
        return saved(client.get("/v1/events", headers=machine(workspace), params={
            "network": ws_id, "type": "workspace.message.posted", "target_agents": target,
        }))["events"]

    agent_events = [item for item in poll("agent-alpha") if item["metadata"].get("approval_id") == approval_id]
    other_events = [item for item in poll("agent-beta") if item["metadata"].get("approval_id") == approval_id]
    with Session(db.get_bind()) as reader:
        approval = reader.get(ApprovalRequest, approval_id)
        if decision == "partial":
            assert approval.resolution_event_id is None
            assert approval.policy_requirements["approved_by"] == ["first-reviewer@issue.test"]
            assert len(agent_events) == len(other_events) == 1
            (notice,) = agent_events
            assert notice["id"] == other_events[0]["id"]
            assert notice["payload"]["message_type"] == "approval"
            assert not notice["metadata"].get("target_agents")
            assert starts == []
            return
        assert other_events == []
        (wake,) = agent_events
        assert wake["payload"]["approval"]["status"] == approval.status
        assert wake["metadata"]["target_agents"] == ["agent-alpha"]
        if decision == "approve":
            assert starts == [("approved", wake["id"], f"openagents-{wake['id']}")]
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


def test_room_consent_is_not_a_direct_grant_and_is_read_again_when_releasing(
    client, db, workspace, sign_in,
):
    owner = sign_in(workspace, "agent-owner")
    requester = sign_in(workspace, "requester")
    admin = sign_in(workspace, "other-admin", "admin")
    ws_id = workspace["id"]
    channel = room(db, workspace, "approval-consent")
    attach_private_agent(db, workspace, channel)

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
    assert saved(client.patch(setting, headers=owner, json={"network": ws_id, "enabled": False})) == {
        "enabled": False, "mode": "no",
    }
    assert decide(client, workspace, approval_id, owner).status_code == 403
    with Session(db.get_bind()) as reader:
        assert reader.get(ApprovalRequest, approval_id).status == "pending"
        assert reader.get(ApprovalRequest, approval_id).resolution_event_id is None
        assert reader.get(EventRecord, held["id"]).metadata_["target_agents"] == ["__no_response__"]

    assert saved(client.post(grant, headers=owner, json=grant_body)) == {
        "granted": True, "email": "requester@issue.test",
    }
    assert saved(client.post(grant, headers=owner, json=grant_body))["already_granted"] is True
    assert client.post(request, headers=requester, json=request_body).status_code == 200


@pytest.mark.parametrize("thread_only", [False, True])
def test_agent_access_requests_keep_distinct_grant_scopes_and_no_deadline(
    client, db, workspace, sign_in, monkeypatch, thread_only,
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
