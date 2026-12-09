"""Parity pins through the Knowledge REST and signed bot tool entries."""


from app.models import (
    Channel, ChannelAgentSharing, ChannelHumanMember, ChannelMember, KnowledgeBody,
    KnowledgeEntry, ResourceGrant,
)
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.knowledge_characterization_helpers import (
    bot_call, bot_token, entry_events, seed_bot, seed_entry, seed_workspace,
)


def test_admin_cannot_read_the_private_entry_its_owner_can_manage(client, db, sign_in):
    """characterization; split in P2–P3. Management authority does not grant access to private contents."""
    workspace = seed_workspace(db, "knowledge-management")
    owner = sign_in(workspace, "writer", role="owner")
    admin = sign_in(workspace, "another-admin", role="admin")
    seed_entry(db, workspace, "public", owner="human:writer@issue.test", visibility="public")
    seed_entry(db, workspace, "private", owner="human:writer@issue.test", visibility="private")
    db.commit()

    assert saved(client.get("/v1/knowledge/private", headers=owner))["can_manage"] is True
    assert client.get("/v1/knowledge/private", headers=admin).status_code == 403


def test_rest_bot_point_read_can_inherit_knowledge_the_list_omits(client, db, sign_in):
    """characterization; split in P2–P3. REST's point evaluator can inherit the bot owner's private access."""
    workspace = seed_workspace(db, "knowledge-point-bulk")
    sign_in(workspace, "writer")
    bot = seed_bot(db, workspace)
    seed_entry(db, workspace, "owned", visibility="private", owner="human:writer@issue.test")
    seed_entry(db, workspace, "everyone", visibility="public")
    db.commit()
    headers = {**machine(workspace), "X-Agent-Name": bot.agent_name}
    listed = saved(client.get("/v1/knowledge", headers=headers, params={"network": workspace["id"]}))
    assert [row["id"] for row in listed["entries"]] == ["everyone"]
    assert saved(client.get("/v1/knowledge/owned", headers=headers))["content"] == "Stored Markdown"


def test_shared_bot_can_read_with_a_direct_grant(client, db, sign_in):
    """characterization; split in P2–P3. A direct read lets the shared bot find the entry."""
    workspace = seed_workspace(db, "knowledge-shared-bot")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace)
    seed_entry(db, workspace, "inherited", visibility="private", owner="human:writer@issue.test")
    seed_entry(db, workspace, "direct", visibility="private", owner="human:someone-else@issue.test")
    db.add_all([
        ResourceGrant(workspace_id=workspace["id"], resource_kind="agent", resource_id=cfg.agent_name,
                      grantee_kind="human", grantee_id="another@issue.test", rights=["act"]),
        ResourceGrant(workspace_id=workspace["id"], resource_kind="knowledge", resource_id="direct",
                      grantee_kind="agent", grantee_id=cfg.agent_name, rights=["read"]),
    ])
    db.commit()
    token = bot_token(cfg)
    found = saved(bot_call(client, token, "read", {"id": "direct"}))
    assert found["ok"] and "Stored Markdown" in found["text"]


def test_bulk_projection_includes_a_matching_thread_shared_agent_name(client, db, sign_in):
    """characterization; split in P2–P3. A matching legacy thread-share key appears only in the list."""
    workspace = seed_workspace(db, "knowledge-thread-share")
    sign_in(workspace, "writer")
    reader = sign_in(workspace, "reader")
    cfg = seed_bot(db, workspace)
    channel = Channel(workspace_id=workspace["id"], name="shared-room", status="active", visibility="public")
    db.add(channel)
    db.flush()
    db.add_all([
        ChannelAgentSharing(channel_id=channel.id, owner_email="writer@issue.test", enabled=True),
        ChannelHumanMember(channel_id=channel.id, user_email="writer@issue.test"),
        ChannelHumanMember(channel_id=channel.id, user_email="reader@issue.test"),
        ChannelMember(channel_id=channel.id, agent_name=cfg.agent_name),
    ])
    seed_entry(db, workspace, cfg.agent_name, visibility="private", owner="human:writer@issue.test")
    seed_entry(db, workspace, "other-private", visibility="private", owner="human:writer@issue.test")
    db.commit()
    listed = saved(client.get("/v1/knowledge", headers=reader, params={"network": workspace["id"]}))
    assert [row["id"] for row in listed["entries"]] == [cfg.agent_name]
    assert client.get(f"/v1/knowledge/{cfg.agent_name}", headers=reader).status_code == 403


def test_raw_knowledge_change_event_is_a_record_without_state_mutation(client, db):
    """characterization; split in P2–P3. A client can record the opaque kind without editing Knowledge."""
    workspace = seed_workspace(db, "knowledge-opaque-event")
    seed_entry(db, workspace, "entry", title="Real title", body="Real Markdown")
    db.commit()
    receipt = saved(client.post("/v1/events", headers=machine(workspace), json={
        "network": workspace["id"], "type": "workspace.knowledge.updated", "target": "core", "source": "human:user",
        "payload": {"entry_id": "entry", "title": "Event-only title", "content": "Event-only text"},
    }))
    (recorded,) = entry_events(db, workspace)
    assert recorded.id == receipt["id"] and recorded.payload["title"] == "Event-only title"
    assert db.get(KnowledgeEntry, "entry").title == "Real title"
    assert db.get(KnowledgeBody, "entry").content == "Real Markdown"
