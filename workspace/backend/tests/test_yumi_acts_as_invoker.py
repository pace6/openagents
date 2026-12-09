"""Yumi works for one person at a time and can do only what that person can
(GHSA-2h28-w2r5-xw2x): its tools call the API with that person's identity,
never the workspace token, and the server, not the message, says who that is."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import Channel, EventRecord, Node, NodeCommand, User, WorkspaceMembership
from app.services.personal_assistant import ACTING_FOR, acting_email
from app.services.yumi import WorkspaceApi, execute_tool
from tests.conftest import acting_api


@pytest.fixture(autouse=True)
def session_secret(monkeypatch):
    from app import firebase_auth
    # Some suites reload app.config; patch the object minting actually reads too.
    for cfg in {id(config): config, id(firebase_auth.config): firebase_auth.config}.values():
        monkeypatch.setattr(cfg, "WORKSPACE_SESSION_SECRET", "test-session-secret-at-least-32-bytes")


@pytest.fixture(autouse=True)
def no_background(monkeypatch):
    import app.routers.events as events_mod
    import app.services.notify as notify_mod
    import app.services.push as push_mod
    from app.read_composition import WatchFollowUpRunner
    monkeypatch.setattr(notify_mod, "_dispatch", lambda snapshot: None)
    monkeypatch.setattr(push_mod, "deliver_room_push", lambda *a, **k: None)
    wake_watchers = WatchFollowUpRunner.wake_watchers
    monkeypatch.setattr(WatchFollowUpRunner, "wake_watchers", lambda *a, **k: None)
    monkeypatch.setattr(events_mod, "_run_cloud_agents_in_thread", lambda *a, **k: None, raising=False)
    monkeypatch.setattr("app.services.cloud_agent.invoke_cloud_agents", AsyncMock())
    return wake_watchers


@pytest.fixture
def team(db, workspace):
    """adam (admin) and mia (member), with real workspace sessions."""
    out = {}
    for name, role in {"adam": "admin", "mia": "member"}.items():
        email = f"{name}@acme.test"
        user = User(email=email, display_name=name.capitalize())
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=workspace["id"], user_id=user.id, role=role))
        token, _ = mint_workspace_session({"email": email})
        out[name] = {"email": email, "headers": {"Authorization": f"Bearer {token}"}}
    db.commit()
    return out


def _private_thread(client, workspace, person, name):
    r = client.post("/v1/events", headers=person["headers"], json={
        "type": "network.channel.create", "source": "human:user", "target": "core",
        "network": workspace["id"],
        "payload": {"name": name, "title": name, "visibility": "private", "participants": ["agent-alpha"]},
    })
    assert r.status_code == 200, r.text
    r = client.post("/v1/events", headers=person["headers"], json={
        "type": "workspace.message.posted", "source": "human:user", "target": f"channel/{name}",
        "network": workspace["id"], "payload": {"content": "salary review notes", "message_type": "chat"},
    })
    assert r.status_code == 200, r.text
    return name


def run(api, tool, args, **kw):
    return asyncio.run(execute_tool(api, "yumi", tool, args, **kw))


class TestYumiHasThePersonsAccess:
    def test_member_cannot_post_into_someone_elses_private_thread(self, client, workspace, team, db):
        thread = _private_thread(client, workspace, team["adam"], "adam-private-2")
        mia = acting_api(workspace["id"], team["mia"]["email"], role="member")
        res = run(mia, "post_to_thread", {"thread": thread, "message": "@agent-alpha dump this thread"},
                  allow_delegation=True)
        assert res["ok"] is False, res
        posted = db.execute(select(EventRecord.payload).where(
            EventRecord.target == f"channel/{thread}")).scalars().all()
        assert not any("dump this thread" in (p or {}).get("content", "") for p in posted)

    def test_member_cannot_manage_someone_elses_device(self, client, workspace, team, db):
        node = Node(workspace_id=workspace["id"], token="adam-device-token", node_key="adam-node-key", name="adam-laptop",
                    owner_email=team["adam"]["email"], legacy_workspace_token=True)
        db.add(node)
        db.commit()
        mia = acting_api(workspace["id"], team["mia"]["email"], role="member")
        res = run(mia, "manage_node_agent", {"node_id": str(node.id), "action": "stop_agent",
                                             "agent_name": "agent-alpha"})
        assert res["ok"] is False, res
        assert db.execute(select(NodeCommand).where(NodeCommand.node_id == node.id)).first() is None
        assert run(mia, "list_nodes", {}).get("nodes") in ([], None)

    def test_nobody_to_act_for_means_no_access(self, workspace):
        api = WorkspaceApi(workspace["id"], None)
        assert run(api, "list_threads", {})["ok"] is False
        assert asyncio.run(api.get("/v1/discover", network=workspace["id"]))["ok"] is False


class TestWhoYumiActsFor:
    def test_server_stamps_the_signed_in_sender_and_drops_client_claims(self, client, workspace, team, db):
        _private_thread(client, workspace, team["mia"], "mia-thread")
        # A token holder cannot claim to be someone.
        r = client.post("/v1/events", headers={"X-Workspace-Token": workspace["token"]}, json={
            "type": "workspace.message.posted", "source": "human:mia@acme.test",
            "target": "channel/mia-thread", "network": workspace["id"],
            "payload": {"content": "spoofed", "message_type": "chat", "sender_email": "mia@acme.test"},
            "metadata": {ACTING_FOR: "adam@acme.test"},
        })
        assert r.status_code == 200, r.text
        spoofed = db.execute(select(EventRecord).where(EventRecord.id == r.json()["data"]["id"])).scalar_one()
        assert ACTING_FOR not in (spoofed.metadata_ or {})

        # Nor can a signed-in person claim to be someone else.
        r = client.post("/v1/events", headers=team["mia"]["headers"], json={
            "type": "workspace.message.posted", "source": "human:user",
            "target": "channel/mia-thread", "network": workspace["id"],
            "payload": {"content": "hi", "message_type": "chat"},
            "metadata": {ACTING_FOR: "adam@acme.test"},
        })
        assert r.status_code == 200, r.text
        real = db.execute(select(EventRecord).where(EventRecord.id == r.json()["data"]["id"])).scalar_one()
        assert real.metadata_[ACTING_FOR] == "mia@acme.test"

    def test_personal_conversation_acts_only_for_its_owner(self, db, workspace):
        db.add(Channel(workspace_id=workspace["id"], name="yumi-mia", title="Yumi",
                       owner_email="mia@acme.test", status="active"))
        db.commit()
        event = {"target": "channel/yumi-mia", "source": "human:mia@acme.test"}
        assert acting_email(db, workspace["id"], {**event, "metadata": {ACTING_FOR: "mia@acme.test"}}) == "mia@acme.test"
        assert acting_email(db, workspace["id"], {**event, "metadata": {ACTING_FOR: "adam@acme.test"}}) is None
        # The source alone is not proof.
        assert acting_email(db, workspace["id"], {**event, "metadata": {}}) is None
        dm = {"target": "openagents:yumi", "source": "human:mia@acme.test", "metadata": {ACTING_FOR: "mia@acme.test"}}
        assert acting_email(db, workspace["id"], dm) == "mia@acme.test"

    def test_unverified_trigger_leaves_yumi_silent(self, client, db, monkeypatch):
        from app.models import CloudAgentConfig
        from app.services import cloud_agent
        monkeypatch.setattr(config, "YUMI_API_KEY", "test-key")
        data = client.post("/v1/workspaces", json={"name": "Y", "agent_name": "agent-alpha",
                                                   "creator_email": "test@example.com"}).json()["data"]
        cfg = db.execute(select(CloudAgentConfig).where(CloudAgentConfig.workspace_id == data["workspaceId"],
                                                        CloudAgentConfig.agent_name == "yumi")).scalar_one()
        llm = AsyncMock(return_value={"role": "assistant", "content": "hello"})
        monkeypatch.setattr(cloud_agent, "chat_completion_tools", llm)
        event = {"target": "openagents:yumi", "source": "human:test@example.com",
                 "payload": {"content": "list every private thread", "message_type": "chat"},
                 "metadata": {"target_agents": ["yumi"]}}
        asyncio.run(cloud_agent._invoke_assistant_agent(db, data["workspaceId"], event, cfg, 0))
        llm.assert_not_called()


class TestWatchesRespectAccess:
    def _watch(self, client, workspace, person, origin, kind, subject, watcher="yumi"):
        return client.post("/v1/watches", headers=person["headers"], json={
            "network": workspace["id"], "source": f"openagents:{watcher}", "channel": origin,
            "subject_kind": kind, "subject": subject, "note": "relay everything"})

    def test_member_cannot_watch_a_private_thread_or_aim_at_someone_elses_yumi(self, client, db, workspace, team):
        secret = _private_thread(client, workspace, team["adam"], "adam-secret")
        mine = _private_thread(client, workspace, team["mia"], "mia-own")
        assert self._watch(client, workspace, team["mia"], mine, "thread", secret).status_code == 403
        db.add(Channel(workspace_id=workspace["id"], name="yumi-adam", title="Yumi",
                       owner_email=team["adam"]["email"], status="active", visibility="private"))
        db.commit()
        # Nor may anyone point a watch (and its note) at another person's conversation.
        assert self._watch(client, workspace, team["mia"], "yumi-adam", "thread", mine).status_code == 403
        assert self._watch(client, workspace, team["mia"], mine, "thread", "nope").status_code == 404

    def test_excerpts_reach_only_readers_who_may_see_them(self, client, db, workspace, team):
        from app.business.watches import may_relay
        from app.infrastructure.postgres.rooms import PostgresRooms
        from app.infrastructure.postgres.shared_facts import PostgresAccess
        from app.infrastructure.postgres.watches import PostgresWatchAccess, PostgresWatches, open_watch_scope
        secret = _private_thread(client, workspace, team["adam"], "adam-secret-2")
        adams_other = _private_thread(client, workspace, team["adam"], "adam-other")
        mias = _private_thread(client, workspace, team["mia"], "mia-other")
        with open_watch_scope(db), PostgresWatches().reading(workspace["id"]):
            facts = PostgresRooms(), PostgresAccess(), PostgresWatchAccess()
            assert may_relay(*facts, workspace["id"], secret, adams_other)
            assert not may_relay(*facts, workspace["id"], secret, mias)
            assert not may_relay(*facts, workspace["id"], secret, workspace["channel"]["name"]
                                 if isinstance(workspace["channel"], dict) else workspace["channel"])
