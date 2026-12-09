"""Parity pins through the Knowledge REST and signed bot tool entries."""

import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import config
from app.models import (
    Channel, ChannelAgentSharing, ChannelHumanMember, ChannelMember, EventRecord, KnowledgeBody,
    KnowledgeEntry, KnowledgeFolder, Node, ResourceGrant,
)
from app.services import dots_agent, grokbot_agent
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.knowledge_characterization_helpers import (
    bot_call, bot_token, entry_events, mcp_call, seed_bot, seed_entry, seed_workspace,
)
from tests.postgres_helpers import worker_pg as pg  # noqa: F401


@pytest.mark.parametrize(("method", "suffix", "missing"), [
    ("GET", "", 404), ("PUT", "", 404), ("DELETE", "", 404), ("POST", "/restore", 401),
])
def test_id_routes_keep_their_lookup_and_credential_order(client, db, sign_in, method, suffix, missing):
    """characterization; split in P2–P3. Restore checks credentials before looking up the id."""
    home = seed_workspace(db, "knowledge-id-scope")
    other = seed_workspace(db, "knowledge-foreign-scope")
    member = sign_in(home, "writer")
    seed_entry(db, home, "entry", visibility="public")
    db.add(Node(workspace_id=home["id"], node_key="this-device", token="node-knowledge-home"))
    db.add(Node(workspace_id=other["id"], node_key="other-device", token="node-knowledge-foreign"))
    db.commit()

    def call(key, headers, workspace=home):
        """Put the network in the location used by this production route."""
        network = {"network": workspace["id"]}
        request = {"json": network} if method in ("POST", "PUT") else {"params": network}
        return client.request(method, f"/v1/knowledge/{key}{suffix}", headers=headers, **request)

    foreign = {"X-Workspace-Token": "node-knowledge-foreign"}
    assert call("missing", foreign).status_code == missing
    assert call("entry", foreign).status_code == 401
    if method == "GET":
        assert saved(call("entry", member))["id"] == "entry"
        assert saved(call("entry", {"X-Workspace-Token": "node-knowledge-home"}))["id"] == "entry"
    elif suffix == "/restore":
        # Restore scopes the row to the authorized Workspace before looking at status.
        assert call("entry", foreign, other).status_code == 404


def test_slug_read_authenticates_before_lookup_and_matches_exact_workspace_slug(client, db, sign_in):
    """characterization; split in P2–P3. A missing slug does not bypass the Workspace gate."""
    home = seed_workspace(db, "knowledge-slug-scope")
    other = seed_workspace(db, "knowledge-other-slug")
    viewer = sign_in(home, "reader")
    seed_entry(db, home, "local", slug="shared-name", body="local body", visibility="public")
    seed_entry(db, other, "foreign", slug="shared-name", body="foreign body", visibility="public")
    db.commit()

    def read(slug, headers):
        """Read the slug in the requested Workspace."""
        return client.get(f"/v1/knowledge/by-slug/{slug}", headers=headers, params={"network": home["id"]})

    assert read("missing", machine(other)).status_code == 401
    assert read("SHARED-NAME", viewer).status_code == 404
    result = saved(read("shared-name", viewer))
    assert (result["id"], result["content"]) == ("local", "local body")


def test_list_blank_status_machine_count_and_member_page_use_different_sets(client, db, sign_in):
    """characterization; split in P2–P3. Filter member rows before offset, and count active for a blank machine filter."""
    workspace = seed_workspace(db, "knowledge-list-scope")
    reader = sign_in(workspace, "reader")
    now = datetime.now(timezone.utc)
    seed_entry(db, workspace, "last-public", visibility="public", updated_at=now)
    seed_entry(db, workspace, "first-public", visibility="public", updated_at=now + timedelta(seconds=1))
    seed_entry(db, workspace, "hidden", owner="human:writer@issue.test", visibility="private",
               updated_at=now + timedelta(seconds=2))
    seed_entry(db, workspace, "trashed", visibility="public", status="deleted", updated_at=now + timedelta(seconds=3))
    db.commit()

    result = saved(client.get("/v1/knowledge", params={"network": workspace["id"], "status": ""},
                              headers=machine(workspace)))
    assert [row["id"] for row in result["entries"]] == ["trashed", "hidden", "first-public", "last-public"]
    assert result["total"] == 3
    result = saved(client.get("/v1/knowledge", params={"network": workspace["id"], "limit": 1, "offset": 1},
                              headers=reader))
    assert [row["id"] for row in result["entries"]] == ["last-public"]
    assert result["total"] == 2


def test_signed_create_attribution_and_unknown_visibility_asymmetry(client, db, sign_in):
    """characterization; split in P2–P3. Signed owner and posted source differ, and edit rejects the create fallback."""
    workspace = seed_workspace(db, "knowledge-identity")
    human = sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace)
    source = f"openagents:{cfg.agent_name}"
    headers = {**human, **machine(workspace)}
    fields = {"network": workspace["id"], "source": source, "visibility": "unknown"}
    made = saved(client.post("/v1/knowledge", headers=headers, json={**fields, "title": "Signed", "content": "Body"}))
    assert (made["owner"], made["created_by"], made["visibility"]) == ("human:writer@issue.test", source, "private")
    edit = client.put(f"/v1/knowledge/{made['id']}", headers=headers, json=fields)
    assert edit.status_code == 400
    assert edit.json()["message"] == "visibility must be 'private' or 'public'"

    machine_entry = saved(client.post("/v1/knowledge", headers=machine(workspace), json={
        "network": workspace["id"], "title": "Machine", "content": "Body", "visibility": "unknown",
    }))
    assert (machine_entry["owner"], machine_entry["visibility"]) == ("human:user", "public")
    agent_entry = saved(client.post("/v1/knowledge", headers=machine(workspace), json={
        "network": workspace["id"], "source": source, "title": "Bot by source", "content": "Body",
    }))
    assert (agent_entry["owner"], agent_entry["visibility"]) == (source, "private")


def test_legacy_ownerless_bot_keeps_machine_privileges(client, db):
    """characterization; split in P2–P3. A named ownerless bot in a legacy Workspace stays machine."""
    workspace = seed_workspace(db, "knowledge-legacy", legacy_machine_access=True)
    cfg = seed_bot(db, workspace, owner=None)
    result = saved(client.post("/v1/knowledge", headers=machine(workspace), json={
        "network": workspace["id"], "source": f"openagents:{cfg.agent_name}", "title": "Legacy", "content": "Body",
    }))
    assert result["visibility"] == "public" and result["can_manage"] is True


def test_admin_can_manage_public_but_cannot_read_or_act_on_private_entry(client, db, sign_in):
    """characterization; split in P2–P3. Admin management authority does not grant access to private contents."""
    workspace = seed_workspace(db, "knowledge-management")
    owner = sign_in(workspace, "writer", role="owner")
    admin = sign_in(workspace, "another-admin", role="admin")
    seed_entry(db, workspace, "public", owner="human:writer@issue.test", visibility="public")
    seed_entry(db, workspace, "private", owner="human:writer@issue.test", visibility="private")
    db.commit()

    assert saved(client.get("/v1/knowledge/private", headers=owner))["can_manage"] is True
    assert client.get("/v1/knowledge/private", headers=admin).status_code == 403
    body = {"network": workspace["id"], "visibility": "private"}
    assert client.put("/v1/knowledge/private", headers=admin, json=body).status_code == 403
    assert saved(client.put("/v1/knowledge/public", headers=admin, json=body))["visibility"] == "private"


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


def test_shared_bot_filters_inheritance_but_direct_read_and_act_stay_distinct(client, db, sign_in):
    """characterization; split in P2–P3. A direct read lets the bot find the entry and still leaves writes forbidden."""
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
    denied = saved(bot_call(client, token, "update", {"id": "inherited", "content": "Invalid write"}))
    assert denied == {"ok": False, "text": "No entry with that id that you may read."}
    found = saved(bot_call(client, token, "read", {"id": "direct"}))
    assert found["ok"] and "Stored Markdown" in found["text"]
    denied = saved(bot_call(client, token, "delete", {"id": "direct"}))
    assert denied == {"ok": False, "text": "Refused: No access to this knowledge entry"}
    assert db.get(KnowledgeEntry, "direct").status == "active"


def test_hosted_mcp_uses_casefolded_existing_folder_before_owner_membership_check(client, db, sign_in):
    """characterization; split in P2–P3. An owner outside the Workspace can reuse a folder but cannot create parents."""
    workspace = seed_workspace(db, "knowledge-former-owner")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace, owner="former@issue.test")
    db.add(KnowledgeFolder(workspace_id=workspace["id"], path="Existing"))
    db.commit()
    headers = {"Authorization": f"Bearer {bot_token(cfg)}"}

    def create(title, folder, create_folder=True):
        """Try folder creation through the hosted run's MCP tool."""
        return mcp_call(client, "/v1/mcp/bot", headers, "workspace_create_knowledge", {
            "title": title, "folder": folder, "content": "Body", "create_folder": create_folder,
        })

    accepted = create("Existing placement", "existing")
    assert not accepted.get("isError") and "in Existing" in accepted["content"][0]["text"]
    not_boolean = create("Missing placement", "Existing/New/Leaf", create_folder="true")
    assert not_boolean["isError"] and "Call again with create_folder true" in not_boolean["content"][0]["text"]
    refused = create("Missing placement", "Existing/New/Leaf")
    assert refused["isError"] and "your owner is not one" in refused["content"][0]["text"]
    assert db.scalars(select(KnowledgeFolder.path)).all() == ["Existing"]
    assert db.scalars(select(KnowledgeEntry.folder_path)).all() == ["Existing"]


def test_hosted_mcp_refusal_rolls_back_all_staged_ancestors(client, db, sign_in, pg):
    """characterization; split in P2–P3. A Markdown refusal rolls back each of two staged ancestors."""
    workspace = seed_workspace(db, "knowledge-mcp-rollback")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace)
    headers = {"Authorization": f"Bearer {bot_token(cfg)}"}
    reply = mcp_call(client, "/v1/mcp/bot", headers, "workspace_create_knowledge", {
        "title": "Bad body", "content": "a\x00b", "folder": "New/Nested", "create_folder": True,
    })
    assert reply["isError"] and reply["_meta"]["status"] == 400
    assert "U+0000" in reply["content"][0]["text"]
    with Session(pg) as reader:
        assert reader.scalars(select(KnowledgeFolder.path)).all() == []
        assert reader.scalars(select(KnowledgeEntry.id)).all() == []
        assert entry_events(reader, workspace) == []


def test_knowledge_read_cursor_rejects_changed_updated_at(client, db, sign_in, monkeypatch):
    """characterization; split in P2–P3. A body cursor is bound to the entry's previous revision."""
    workspace = seed_workspace(db, "knowledge-cursor")
    owner = sign_in(workspace, "writer", role="owner")
    cfg = seed_bot(db, workspace)
    seed_entry(db, workspace, "paged", body="Old notes on the project.\n" * 30, visibility="public")
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 300)
    token = bot_token(cfg)
    first = saved(bot_call(client, token, "read", {"id": "paged"}))
    cursor = re.search(r"^Cursor: (\S+)$", first["text"], re.M).group(1)
    saved(client.put("/v1/knowledge/paged", headers=owner, json={
        "network": workspace["id"], "content": "New body started after the cursor.",
    }))
    stale = saved(bot_call(client, token, "read", {"id": "paged", "cursor": cursor}))
    assert stale["ok"] is False and stale["text"].startswith("Invalid cursor for this read.")
    assert "New body" not in stale["text"]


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


def test_grok_search_ranks_wildcard_metadata_before_literal_body_and_pages_visible_rows(client, db, sign_in, monkeypatch):
    """characterization; split in P2–P3. Metadata and Markdown match the same query by different rules."""
    workspace = seed_workspace(db, "knowledge-search-order")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace, provider="grokbot")
    now = datetime.now(timezone.utc)
    seed_entry(db, workspace, "metadata", visibility="public", title="100 percent ready", updated_at=now,
               description="Visible metadata entry " + "x" * 155)
    seed_entry(db, workspace, "body", visibility="public", title="Literal entry", body="We are 100% ready to ship.",
               updated_at=now + timedelta(seconds=1))
    seed_entry(db, workspace, "wildcard-body", visibility="public", title="Body decoy",
               body="We are 100 percent ready to ship.", updated_at=now + timedelta(seconds=2))
    seed_entry(db, workspace, "private", visibility="private", owner="human:other@issue.test", title="100% ready later",
               updated_at=now + timedelta(seconds=3))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 285)
    headers = {grokbot_agent.KEY_HEADER: grokbot_agent.connection_key(workspace["id"], "writer@issue.test")}
    path = "/v1/mcp/grok"
    call = {"bot": cfg.agent_name, "query": "100% ready"}
    first = mcp_call(client, path, headers, "workspace_search_knowledge", call)["content"][0]["text"]
    assert re.findall(r"^- id ([\w-]+)", first, re.M) == ["metadata"]
    cursor = re.search(r"^Cursor: (\S+)$", first, re.M).group(1)
    second = mcp_call(client, path, headers, "workspace_search_knowledge", {**call, "cursor": cursor})["content"][0]["text"]
    assert re.findall(r"^- id ([\w-]+)", second, re.M) == ["body"]
    assert "Body match excerpt" in second and "100% ready to ship" in second and "Cursor:" not in second


def test_signed_dots_wake_context_falls_back_to_created_at_for_titles(client, db, sign_in):
    """characterization; split in P2–P3. Incremental wake history includes readable titles without exposing body text."""
    workspace = seed_workspace(db, "knowledge-wake-titles")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace, provider="dots")
    channel = Channel(workspace_id=workspace["id"], name="general", status="active", visibility="public")
    db.add(channel)
    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    titled = seed_entry(db, workspace, "public-note", title="Public guide", body="Public guide body text",
                        visibility="public", created_at=created)
    titled.updated_at = None
    seed_entry(db, workspace, "private-note", title="Hidden guide", body="Hidden guide body text",
               visibility="private", owner="human:another@issue.test")
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    db.add_all([
        EventRecord(id="anchor", network_id=workspace["id"], type="workspace.message.posted", target="channel/general",
                    source=f"openagents:{cfg.agent_name}", timestamp=now - 1000, visibility="channel",
                    payload={"content": "Last answer"}),
        EventRecord(id="wake", network_id=workspace["id"], type="workspace.message.posted", target="channel/general",
                    source="human:writer@issue.test", timestamp=now, visibility="channel",
                    payload={"content": "Read @knowledge:private-note and @knowledge:public-note"}),
    ])
    db.commit()
    key = dots_agent.connection_key(workspace["id"], "writer@issue.test")
    ref = grokbot_agent._sign("dots-wake", {
        "a": cfg.id, "c": "channel/general", "s": "human:writer@issue.test", "e": "wake", "ts": now, "d": 0,
        "t": now // 1000,
    })
    path = f"/v1/mcp/dots/{key}"
    full = mcp_call(client, path, {}, "workspace_read_thread", {"reference": ref})
    assert not full.get("isError") and "Public guide body text" in full["content"][0]["text"]
    assert "Hidden guide" not in full["content"][0]["text"]
    incremental = mcp_call(client, path, {}, "workspace_read_thread", {"reference": ref, "until_id": "anchor"})
    assert not incremental.get("isError")
    rendered = incremental["content"][0]["text"]
    assert f"Public guide · last updated {created.isoformat()}" in rendered
    assert "Public guide body text" not in rendered and "Hidden guide" not in rendered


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


def test_rest_folder_names_and_parent_lookup_are_exact(client, db):
    """characterization; split in P2–P3. REST can create case-distinct folders and requires the exact parent."""
    workspace = seed_workspace(db, "knowledge-folder-case")
    db.add(KnowledgeFolder(workspace_id=workspace["id"], path="Root"))
    db.commit()
    headers = machine(workspace)
    root = "/v1/knowledge-folders"
    response = client.post(root, headers=headers, json={"network": workspace["id"], "path": "root/Child"})
    assert response.status_code == 404 and response.json() == {"detail": "Knowledge folder not found"}
    assert saved(client.post(root, headers=headers, json={"network": workspace["id"], "path": "root"})) == {"path": "root"}
    assert set(db.scalars(select(KnowledgeFolder.path))) == {"Root", "root"}
    assert entry_events(db, workspace) == []


def test_case_only_rename_moves_trash_without_counting_it_and_noop_does_not_record(client, db):
    """characterization; split in P2–P3. One active entry counts, a trashed descendant moves, and a no-op has no event."""
    workspace = seed_workspace(db, "knowledge-case-rename")
    db.add_all(KnowledgeFolder(workspace_id=workspace["id"], path=path) for path in ("Root", "Root/Child"))
    seed_entry(db, workspace, "live", folder_path="Root", visibility="public")
    seed_entry(db, workspace, "trash", folder_path="Root/Child", status="deleted", visibility="private")
    db.commit()
    root = "/v1/knowledge-folders"
    fields = {"network": workspace["id"], "path": "ROOT", "new_path": "root"}
    result = saved(client.patch(root, headers=machine(workspace), json=fields))
    assert result == {"path": "root", "updated": 1}
    assert saved(client.patch(root, headers=machine(workspace), json=fields)) == {"path": "root", "updated": 0}
    assert db.get(KnowledgeEntry, "trash").folder_path == "root/Child"
    assert set(db.scalars(select(KnowledgeFolder.path))) == {"root", "root/Child"}
    (recorded,) = entry_events(db, workspace)
    assert recorded.payload == {"path": "Root", "new_path": "root", "count": 1}


def test_agent_can_restore_a_decision_log_without_using_the_edit_rule(client, db, sign_in):
    """characterization; split in P2–P3. A decision-log title blocks agent edits without blocking restore."""
    workspace = seed_workspace(db, "knowledge-restore-decision-log")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace)
    seed_entry(db, workspace, "decisions", title="Decisions for channel general", status="deleted", visibility="public")
    db.commit()
    restored = saved(client.post("/v1/knowledge/decisions/restore", headers=machine(workspace), json={
        "network": workspace["id"], "source": f"openagents:{cfg.agent_name}",
    }))
    assert restored["status"] == "active" and restored["title"] == "Decisions for channel general"
