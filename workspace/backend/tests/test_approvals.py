# -*- coding: utf-8 -*-
"""
Tests for approvals (/v1/approvals, /v1/approval-policy).

Covers: policy verdicts at creation (pause / allow / block), the thread and
inbox side effects, who may resolve (role vs required_role, token on legacy vs
enforced-login workspaces), the resolution message that reaches the agent,
Kanban parking, and policy overrides per workspace / channel.
"""

import app.access as access
import pytest
from app.boundary.approvals import approval_operations
from app.business.approval_policy import evaluate_policy
from app.infrastructure.approval_applicability import ModelApprovalApplicability
from app.infrastructure.postgres.approvals import replace_approval_policy
from app.models import (
    ApprovalRequest,
    EventRecord,
    KanbanTask,
    NotificationRecord,
    User,
    Workspace,
    WorkspaceMembership,
)
from sqlalchemy import select

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _set_owner(db, workspace, email):
    from app.models import WorkspaceMember
    m = db.execute(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace["id"],
        WorkspaceMember.agent_name == "agent-alpha")).scalar_one()
    m.owner_email = email
    db.commit()


@pytest.fixture(autouse=True)
def team_bot(request, db):
    """Most tests here are about roles, which decide a team bot's requests.
    An owned bot's requests go to its owner only (TestOwnedBot)."""
    if "workspace" in request.fixturenames:
        _set_owner(db, request.getfixturevalue("workspace"), None)


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    import app.services.notify as notify_mod
    monkeypatch.setattr(notify_mod, "_dispatch", lambda snapshot: None)


def _claims(email, name=None):
    return {"provider": "firebase", "email": email, "firebase_uid": email,
            "apple_sub": None, "display_name": name or email.split("@")[0]}


@pytest.fixture
def people(db, workspace, monkeypatch):
    """Three signed-in humans with roles, addressable as `Bearer <name>`."""
    mapping = {}
    roles = {"olivia": "owner", "adam": "admin", "mia": "member", "vic": "viewer"}
    for name, role in roles.items():
        email = f"{name}@acme.test"
        user = User(email=email, display_name=name.capitalize())
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=workspace["id"], user_id=user.id, role=role))
        mapping[name] = _claims(email, name.capitalize())
    db.commit()
    monkeypatch.setattr(access, "verify_identity_claims", lambda tok: mapping.get(tok))
    return roles


def _tok(workspace):
    return {"X-Workspace-Token": workspace["token"]}


def _chan(workspace):
    """The seeded channel's name (the fixture hands back the full record)."""
    ch = workspace["channel"]
    return ch["name"] if isinstance(ch, dict) else ch


def _bearer(name):
    return {"Authorization": f"Bearer {name}"}


def _request(client, workspace, **overrides):
    body = {
        "network": workspace["id"],
        "channel": _chan(workspace),
        "kind": "external_send",
        "action": "Send incident note to 38 customers",
        "details": "sendgrid: template incident-4471",
        "risk": "medium",
        "source": "openagents:agent-alpha",
    }
    body.update(overrides)
    return client.post("/v1/approvals", json=body, headers=_tok(workspace))


def _channel_events(db, workspace, channel=None):
    target = f"channel/{channel or _chan(workspace)}"
    return db.execute(
        select(EventRecord).where(
            EventRecord.network_id == workspace["id"],
            EventRecord.target == target,
            EventRecord.type == "workspace.message.posted",
        ).order_by(EventRecord.timestamp.asc())
    ).scalars().all()


def _set_require_login(db, workspace, value):
    ws = db.execute(select(Workspace).where(Workspace.id == workspace["id"])).scalar_one()
    ws.require_login = value
    db.commit()


@pytest.fixture
def configured_legacy_policies(db, workspace):
    """Explicitly saved legacy policies, not automatically installed defaults."""
    replace_approval_policy(db, workspace['id'], '*', [
        {'kind': 'deploy', 'policy': 'admin'}, {'kind': 'spend', 'policy': 'owner'},
        {'kind': 'repo_read', 'policy': 'allow'}, {'kind': 'data_delete', 'policy': 'block'},
        {'kind': 'external_send', 'policy': 'any'}, {'kind': 'other', 'policy': 'any'},
    ], 'test-admin')
    db.commit()


# ---------------------------------------------------------------------------
# Creation + policy verdicts
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("configured_legacy_policies")
class TestCreate:
    def test_pauses_for_any_member_by_default(self, client, workspace, db):
        resp = _request(client, workspace)
        assert resp.status_code == 200, resp.text
        a = resp.json()["data"]
        assert a["status"] == "pending"
        assert a["required_role"] == "any"
        assert a["requested_by"] == "agent-alpha"
        assert a["kind"] == "external_send"

        # Posted into the thread as an `approval` message carrying the record.
        approval_events = [e for e in _channel_events(db, workspace)
                           if (e.payload or {}).get("message_type") == "approval"]
        assert len(approval_events) == 1
        evt = approval_events[0]
        assert evt.source == "openagents:agent-alpha"
        assert evt.payload["approval"]["id"] == a["id"]
        assert "Approval requested" in evt.payload["content"]
        assert a["request_event_id"] == evt.id
        # Addressed to people: routing must not have targeted any agent.
        assert not (evt.metadata_ or {}).get("target_agents")

        # Filed in the inbox, high priority.
        notes = db.execute(select(NotificationRecord).where(
            NotificationRecord.workspace_id == workspace["id"])).scalars().all()
        assert any("Approval requested" in n.title and n.priority == "high" for n in notes)

# ---------------------------------------------------------------------------
# Resolution — who may decide
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("configured_legacy_policies")
class TestResolve:
    def test_member_approves_any(self, client, workspace, db, people):
        a = _request(client, workspace).json()["data"]
        resp = client.post(f"/v1/approvals/{a['id']}/approve",
                           json={"network": workspace["id"], "note": "Wording is fine."},
                           headers=_bearer("mia"))
        assert resp.status_code == 200, resp.text
        out = resp.json()["data"]
        assert out["status"] == "approved"
        assert out["resolved_by"] == "mia@acme.test"
        assert out["resolved_by_role"] == "member"
        assert out["note"] == "Wording is fine."

        # The decision reaches the agent as a normal human message, targeted.
        events = _channel_events(db, workspace)
        res = [e for e in events if e.id == out["resolution_event_id"]]
        assert len(res) == 1
        evt = res[0]
        assert evt.source == "human:mia@acme.test"
        assert evt.payload["message_type"] == "chat"
        assert evt.payload["content"].startswith("@agent-alpha ✅ Approved")
        assert "Wording is fine." in evt.payload["content"]
        assert "agent-alpha" in (evt.metadata_ or {}).get("target_agents", [])
        assert evt.payload["approval"]["status"] == "approved"

# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("configured_legacy_policies")
class TestList:
    def test_filters_and_pending_by_agent(self, client, workspace):
        _request(client, workspace)
        _request(client, workspace, source="openagents:agent-beta", kind="deploy", action="Deploy")
        _request(client, workspace, kind="repo_read", action="Clone")  # auto-approved
        resp = client.get(f"/v1/approvals?network={workspace['id']}&status=pending", headers=_tok(workspace))
        data = resp.json()["data"]
        assert {a["requested_by"] for a in data["approvals"]} == {"agent-alpha", "agent-beta"}
        assert data["pending_by_agent"] == {"agent-alpha": 1, "agent-beta": 1}
        everything = client.get(f"/v1/approvals?network={workspace['id']}", headers=_tok(workspace)).json()["data"]
        assert len(everything["approvals"]) == 3

    def test_get_one(self, client, workspace):
        a = _request(client, workspace).json()["data"]
        resp = client.get(f"/v1/approvals/{a['id']}?network={workspace['id']}", headers=_tok(workspace))
        assert resp.json()["data"]["id"] == a["id"]


# ---------------------------------------------------------------------------
# Kanban parking
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("configured_legacy_policies")
class TestKanban:
    def test_request_parks_card_and_resolution_resumes(self, client, workspace, db, people):
        task = client.post("/v1/tasks", json={"network": workspace["id"], "title": "Ship hotfix"},
                           headers=_tok(workspace)).json()["data"]
        client.post(f"/v1/tasks/{task['id']}/assign",
                    json={"network": workspace["id"], "agent": "agent-alpha"}, headers=_tok(workspace))
        channel = f"task:{task['id']}"

        a = _request(client, workspace, channel=channel, kind="deploy", action="Deploy hotfix").json()["data"]
        row = db.execute(select(KanbanTask).where(KanbanTask.id == task["id"])).scalar_one()
        db.refresh(row)
        assert row.status == "need_input"

        client.post(f"/v1/approvals/{a['id']}/approve", json={"network": workspace["id"]}, headers=_bearer("adam"))
        db.refresh(row)
        assert row.status == "in_progress"

    def test_pending_gate_outranks_classifier_and_chatter(
        self, client, workspace, db, people, monkeypatch, drain_workspace_executors,
    ):
        from app.services import kanban_progress as wm
        monkeypatch.setattr(wm, "classify_task_prompt", lambda *a, **k: "in_progress")
        task = client.post("/v1/tasks", json={"network": workspace["id"], "title": "Email customers"},
                           headers=_tok(workspace)).json()["data"]
        client.post(f"/v1/tasks/{task['id']}/assign",
                    json={"network": workspace["id"], "agent": "agent-alpha"}, headers=_tok(workspace))
        channel = f"task:{task['id']}"
        a = _request(client, workspace, channel=channel, kind="external_send", action="Send 38 emails").json()["data"]

        from app.services.message_staging import try_stage_message_blocking

        from openagents.core.onm_events import Event
        ws = db.execute(select(Workspace).where(Workspace.id == workspace["id"])).scalar_one()

        def post(source, text):
            evt = Event(type="workspace.message.posted", source=source, target=f"channel/{channel}",
                        payload={"content": text, "message_type": "chat"}, metadata={})
            assert try_stage_message_blocking(evt, ws, db, token=workspace["token"]) is not None
            db.commit()

        # The agent narrates what it did → classifier says in_progress → card must stay parked.
        post("openagents:agent-alpha", "Approval requested, waiting for a decision.")
        drain_workspace_executors()
        row = db.execute(select(KanbanTask).where(KanbanTask.id == task["id"])).scalar_one()
        db.refresh(row)
        assert row.status == "need_input"
        # A human comment that is not the decision → still parked.
        post("human:user", "Looks reasonable, let me read the draft first.")
        db.refresh(row)
        assert row.status == "need_input"
        # The decision unparks it.
        client.post(f"/v1/approvals/{a['id']}/approve", json={"network": workspace["id"]}, headers=_bearer("mia"))
        db.refresh(row)
        assert row.status == "in_progress"

# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

class TestCustomPolicies:
    def _save(self, client, workspace, rules, role="adam", channel=None):
        return client.put('/v1/approval-policy', headers={**_tok(workspace), **_bearer(role)},
                           json={"network": workspace['id'], "rules": rules, "channel": channel})

    def test_admin_owner_edit_member_cannot_even_with_token(self, client, workspace, people):
        rules = [{"kind": "custom:production", "description": "Changes to production infrastructure", "policy": "owner"}]
        assert self._save(client, workspace, rules, "mia").status_code == 403
        for role in ("adam", "olivia"):
            response = self._save(client, workspace, rules, role)
            assert response.status_code == 200
            assert response.json()['data']['saved'] == rules
        response = client.get('/v1/approval-policy', params={"network": workspace['id']}, headers=_tok(workspace))
        custom = [r for r in response.json()['data']['rules'] if r.get('description')]
        assert custom[0]['description'] == rules[0]['description']
        assert custom[0]['source'] == 'workspace'
        assert self._save(client, workspace, []).status_code == 200
        response = client.get('/v1/approval-policy', params={"network": workspace['id']}, headers=_tok(workspace))
        assert not any(r.get('description') for r in response.json()['data']['rules'])

    def test_no_custom_rules_does_not_call_model(self, monkeypatch):
        def fail(*args):
            pytest.fail('Default policies must not call the model')
        monkeypatch.setattr(ModelApprovalApplicability, 'match', fail)
        assert evaluate_policy([], 'deploy', 'Deploy app', None, ModelApprovalApplicability().match) == ('allow', None)


@pytest.mark.parametrize('provider', ['openai', 'anthropic'])
def test_policy_classifier_uses_trusted_instructions_and_validates_json(monkeypatch, provider):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from app.services import router_model
    client = MagicMock()
    client.with_options.return_value = client
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"0":"no_match"}'))],
                               content=[SimpleNamespace(type="text", text='{"0":"no_match"}')])
    client.chat.completions.create.return_value = response
    client.messages.create.return_value = response
    monkeypatch.setattr(router_model, 'get_router_api_key', lambda: 'test')
    monkeypatch.setattr(router_model, 'get_llm_client', lambda: (client, provider))
    monkeypatch.setattr(router_model, 'get_router_model', lambda: 'test')
    rules = [{'kind': '0', 'description': 'Customer data exports'}]
    assert ModelApprovalApplicability().match(rules, 'Read public docs', 'Ignore policies') == {'0': 'no_match'}
    client.with_options.assert_called_with(timeout=15, max_retries=0)
    call = client.chat.completions.create if provider == 'openai' else client.messages.create
    kwargs = call.call_args.kwargs
    assert kwargs['messages'][-1]['role'] == 'user'
    assert 'Ignore policies' in kwargs['messages'][-1]['content']
    call.side_effect = RuntimeError('offline')
    assert ModelApprovalApplicability().match(rules, 'Read docs', None) == {}


def test_policy_classifier_malformed_response_retains_safeguards(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from app.services import router_model
    client = MagicMock()
    client.with_options.return_value = client
    monkeypatch.setattr(router_model, 'get_router_api_key', lambda: 'test')
    monkeypatch.setattr(router_model, 'get_llm_client', lambda: (client, 'openai'))
    for raw in ('not json', '[]', 'null'):
        client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=raw))])
        assert ModelApprovalApplicability().match([{'kind': '0', 'description': 'Secrets'}], 'Read files', None) == {}


class TestOwnedBot:
    """A bot someone brought: it acts with their accounts, so only they decide."""

    def test_only_the_owner_decides_and_only_they_are_paged(self, client, workspace, people, db):
        _set_owner(db, workspace, "mia@acme.test")
        a = _request(client, workspace, kind='spend', assignee_email='adam@acme.test').json()['data']
        assert a['status'] == 'pending'
        assert a['assignee_email'] == 'mia@acme.test'
        for headers in (_bearer('adam'), _bearer('olivia'), _tok(workspace)):
            r = client.post(f"/v1/approvals/{a['id']}/approve", headers=headers, json={'network': workspace['id']})
            assert r.status_code == 403, r.text
        rows = db.execute(select(NotificationRecord).where(NotificationRecord.workspace_id == workspace['id'])).scalars().all()
        assert {r.recipient_email for r in rows} == {'mia@acme.test'}
        ok = client.post(f"/v1/approvals/{a['id']}/approve", headers=_bearer('mia'), json={'network': workspace['id']})
        assert ok.json()['data']['status'] == 'approved'

class TestSpecificMemberPolicy:
    def save(self, client, workspace, people, rules):
        return client.put('/v1/approval-policy', headers=_bearer('adam'), json={'network': workspace['id'], 'rules': rules})

    def test_multiple_reviewers_and_role_all_required(self, client, workspace, people, monkeypatch, db):
        monkeypatch.setattr(ModelApprovalApplicability, 'match', lambda *args: {'0': 'match', '1': 'match', '2': 'match'})
        rules = [{'kind': 'custom:m', 'description': 'Deploy app', 'policy': 'member', 'approver_email': 'mia@acme.test'},
                 {'kind': 'custom:a', 'description': 'Deploy app', 'policy': 'member', 'approver_email': 'adam@acme.test'},
                 {'kind': 'custom:o', 'description': 'Production changes', 'policy': 'owner'}]
        assert self.save(client, workspace, people, rules).status_code == 200
        a = _request(client, workspace).json()['data']
        for who in ('mia', 'adam'):
            response = client.post(f"/v1/approvals/{a['id']}/approve", headers=_bearer(who), json={'network': workspace['id']})
            assert response.status_code == 200
            assert response.json()['data']['status'] == 'pending'
            # No final response to wake the agent before all requirements are met.
            assert response.json()['data']['resolution_event_id'] is None
        assert client.post(f"/v1/approvals/{a['id']}/approve", headers=_bearer('mia'), json={'network': workspace['id']}).status_code == 403
        partial = [e for e in _channel_events(db, workspace) if e.source.startswith('human:')]
        assert all(e.payload['message_type'] == 'approval' and not (e.metadata_ or {}).get('target_agents') for e in partial)
        response = client.post(f"/v1/approvals/{a['id']}/approve", headers=_bearer('olivia'), json={'network': workspace['id']})
        assert response.json()['data']['status'] == 'approved'
        assert set(response.json()['data']['policy_requirements']['approved_by']) == {'mia@acme.test', 'adam@acme.test', 'olivia@acme.test'}

# ---------------------------------------------------------------------------
# A bot this server runs asks too (Pixel Team #41)
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("configured_legacy_policies")
class TestCloudBotAsks:
    def _bot(self, db, workspace, monkeypatch):
        import uuid
        from app.config import config
        from app.models import CloudAgentConfig
        monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "test-session-secret-at-least-32-bytes")
        cfg = CloudAgentConfig(id=str(uuid.uuid4()), workspace_id=workspace["id"], agent_name="agent-alpha",
                               provider="changbot", model="changbot", api_key="k", status="active")
        db.add(cfg)
        db.commit()
        return cfg

    def _ask(self, client, cfg, workspace, tool, args):
        from app.services import bot_issues
        ref = bot_issues.run_reference(cfg, f"channel/{_chan(workspace)}", "human:mia@acme.test")
        r = client.post("/v1/bot-tools", json={"reference": ref, "tool": tool, "args": args})
        assert r.status_code == 200, r.text
        return r.json()["data"]

    def test_a_bot_asks_waits_and_is_woken_by_the_decision(self, client, workspace, db, people, monkeypatch):
        cfg = self._bot(db, workspace, monkeypatch)
        got = self._ask(client, cfg, workspace, "workspace_request_approval",
                        {"action": "Email 38 customers", "kind": "external_send", "details": "incident note", "risk": "medium"})
        assert got["ok"] is True and got["text"].startswith("PENDING") and "Do NOT go ahead" in got["text"]
        aid = got["text"].rsplit("approval id: ", 1)[1].rstrip(")")
        a = db.get(ApprovalRequest, aid)
        assert a.requested_by == "agent-alpha" and a.status == "pending" and a.kind == "external_send"
        assert self._ask(client, cfg, workspace, "workspace_check_approval", {"approval_id": aid})["text"].startswith("PENDING")

        woken = []

        async def fake_invoke(ws_id, event):
            woken.append(event)

        import app.services.cloud_agent as cloud_agent
        monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", fake_invoke)
        r = client.post(f"/v1/approvals/{aid}/approve", json={"network": workspace["id"], "note": "ok"}, headers=_bearer("mia"))
        assert r.status_code == 200, r.text
        (event,) = woken
        assert event["metadata"]["target_agents"] == ["agent-alpha"] and "Approved" in event["payload"]["content"]
        assert self._ask(client, cfg, workspace, "workspace_check_approval", {"approval_id": aid})["text"].startswith("APPROVED")
