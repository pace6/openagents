"""Knowledge routes with the driving port replaced at the session boundary."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import re

import pytest

from app.boundary import knowledge
from app.business.files import AgentReader, MachineReader, PersonReader
from app.business.knowledge import (
    EntryDocument, EntryMetadata, EntryPage, EntryView, KnowledgePort, ToolDocument, ToolHit, ToolSearch,
)
from app.config import config
from app.models import Channel, EventRecord, Node
from app.services import dots_agent, grokbot_agent
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.fakes.knowledge import entry
from tests.knowledge_characterization_helpers import bot_call, bot_token, mcp_call, seed_bot, seed_workspace


@pytest.fixture
def knowledge_port(client):
    port = Mock(spec=KnowledgePort)
    previous = knowledge._operations, knowledge._open_scope
    knowledge.bind_knowledge(port, lambda *_: nullcontext())
    try:
        yield port
    finally:
        knowledge.bind_knowledge(*previous)


def test_id_lookup_precedes_workspace_credential_check(client, db, sign_in, knowledge_port):
    home = seed_workspace(db, "knowledge-id-scope")
    other = seed_workspace(db, "knowledge-foreign-scope")
    member = sign_in(home, "writer")
    item = replace(entry("entry"), workspace_id=home["id"])
    db.add_all([
        Node(workspace_id=home["id"], node_key="this-device", token="node-knowledge-home"),
        Node(workspace_id=other["id"], node_key="other-device", token="node-knowledge-foreign"),
    ])
    db.commit()
    knowledge_port.locate_active.side_effect = {"entry": item}.get
    metadata = EntryMetadata(item.created_by, "writer@issue.test", "public", "public", True)
    knowledge_port.read_entry.return_value = EntryDocument(EntryView(item, metadata), "Stored Markdown")
    foreign = {"X-Workspace-Token": "node-knowledge-foreign"}
    assert client.get("/v1/knowledge/missing", headers=foreign).status_code == 404
    assert client.get("/v1/knowledge/entry", headers=foreign).status_code == 401
    knowledge_port.read_entry.assert_not_called()
    assert saved(client.get("/v1/knowledge/entry", headers=member))["id"] == "entry"
    knowledge_port.read_entry.assert_called_once_with(PersonReader("writer@issue.test", "member"), item)
    machine_read = client.get("/v1/knowledge/entry", headers={"X-Workspace-Token": "node-knowledge-home"})
    assert saved(machine_read)["id"] == "entry"
    knowledge_port.read_entry.assert_called_with(MachineReader(), item)


def test_slug_route_authorizes_workspace_before_looking_for_slug(client, db, sign_in, knowledge_port):
    home = seed_workspace(db, "knowledge-slug-scope")
    other = seed_workspace(db, "knowledge-other-slug")
    viewer = sign_in(home, "reader")
    item = replace(entry("local", slug="shared-name"), workspace_id=home["id"])
    knowledge_port.entry_by_slug.side_effect = {"shared-name": item}.get
    knowledge_port.read_entry.return_value = EntryDocument(
        EntryView(item, EntryMetadata(item.created_by, "writer@issue.test", "public", "public", False)), "local body",
    )

    def read(slug, headers):
        return client.get(f"/v1/knowledge/by-slug/{slug}", headers=headers, params={"network": home["id"]})

    assert read("missing", machine(other)).status_code == 401
    knowledge_port.entry_by_slug.assert_not_called()
    assert read("SHARED-NAME", viewer).status_code == 404
    knowledge_port.entry_by_slug.assert_called_once_with("SHARED-NAME")
    result = saved(read("shared-name", viewer))
    assert (result["id"], result["content"]) == ("local", "local body")


def test_machine_list_preserves_the_blank_status_and_omits_body(client, db, knowledge_port):
    workspace = seed_workspace(db, "knowledge-list-scope")
    rows = [entry("trashed", status="deleted"), entry("hidden"), entry("first-public"), entry("last-public")]
    metadata = EntryMetadata("human:writer@issue.test", "writer@issue.test", "public", "public", True)
    knowledge_port.list_entries.return_value = EntryPage([EntryView(row, metadata) for row in rows], 3)
    result = saved(client.get("/v1/knowledge", params={"network": workspace["id"], "status": ""},
                              headers=machine(workspace)))
    knowledge_port.list_entries.assert_called_once_with(MachineReader(), "", 0, 100)
    assert [row["id"] for row in result["entries"]] == ["trashed", "hidden", "first-public", "last-public"]
    assert result["total"] == 3
    assert all("content" not in row and row["storage_key"] is None for row in result["entries"])


@pytest.mark.parametrize("title", [None, "Entry A"], ids=["empty", "entry"])
def test_machine_list_returns_the_total_and_titles(client, db, knowledge_port, title):
    workspace = seed_workspace(db, "knowledge-list-scope")
    metadata = EntryMetadata("human:writer@issue.test", "writer@issue.test", "public", "public", True)
    rows = [] if title is None else [EntryView(entry("entry", title=title), metadata)]
    knowledge_port.list_entries.return_value = EntryPage(rows, len(rows))
    result = saved(client.get("/v1/knowledge", params={"network": workspace["id"]}, headers=machine(workspace)))
    assert result["total"] == len(rows)
    assert [row["title"] for row in result["entries"]] == ([] if title is None else [title])


def test_signed_member_list_threads_the_requested_offset_and_limit(client, db, sign_in, knowledge_port):
    workspace = seed_workspace(db, "knowledge-list-scope")
    reader = sign_in(workspace, "reader")
    item = entry("last-public")
    metadata = EntryMetadata(item.created_by, "writer@issue.test", "public", "public", False)
    knowledge_port.list_entries.return_value = EntryPage([EntryView(item, metadata)], 2)
    result = saved(client.get("/v1/knowledge", params={"network": workspace["id"], "limit": 1, "offset": 1},
                              headers=reader))
    knowledge_port.list_entries.assert_called_once_with(PersonReader("reader@issue.test", "member"), "active", 1, 1)
    assert [row["id"] for row in result["entries"]] == ["last-public"]
    assert result["total"] == 2


def test_signed_read_returns_forbidden_when_the_port_denies(client, db, sign_in, knowledge_port):
    workspace = seed_workspace(db, "knowledge-management")
    admin = sign_in(workspace, "another-admin", role="admin")
    private = replace(entry("private"), workspace_id=workspace["id"])
    knowledge_port.locate_active.return_value = private
    knowledge_port.read_entry.return_value = None
    assert client.get("/v1/knowledge/private", headers=admin).status_code == 403
    knowledge_port.read_entry.assert_called_once_with(PersonReader("another-admin@issue.test", "admin"), private)


def test_signed_folder_list_renders_the_port_result(client, db, sign_in, knowledge_port):
    workspace = seed_workspace(db, "knowledge-folder-scope")
    reader = sign_in(workspace, "vic")
    knowledge_port.folders.return_value = ["Engineering", "Engineering/Plans"]
    response = client.get("/v1/knowledge-folders", params={"network": workspace["id"]}, headers=reader)
    assert saved(response)["folders"] == ["Engineering", "Engineering/Plans"]
    knowledge_port.folders.assert_called_once_with()


def test_signed_read_cursor_is_bound_to_the_entry_revision(client, db, sign_in, knowledge_port, monkeypatch):
    workspace = seed_workspace(db, "knowledge-cursor")
    sign_in(workspace, "writer", role="owner")
    cfg = seed_bot(db, workspace)
    item = entry("paged")
    next_item = replace(item, updated_at=item.created_at + timedelta(seconds=1))
    next_body = Mock(return_value="New body started after the cursor.")
    knowledge_port.tool_read.side_effect = [
        ToolDocument(item, lambda: "Old notes on the project.\n" * 30),
        ToolDocument(next_item, next_body),
    ]
    monkeypatch.setattr(config, "BOT_READ_CHARS", 300)
    token = bot_token(cfg)
    first = saved(bot_call(client, token, "read", {"id": "paged"}))
    cursor = re.search(r"^Cursor: (\S+)$", first["text"], re.M).group(1)
    stale = saved(bot_call(client, token, "read", {"id": "paged", "cursor": cursor}))
    assert stale["ok"] is False and stale["text"].startswith("Invalid cursor for this read.")
    assert "New body" not in stale["text"]
    next_body.assert_not_called()
    knowledge_port.tool_read.assert_called_with(AgentReader(cfg.agent_name, "writer@issue.test"), "paged")


def test_grok_search_renders_and_resumes_visible_hits(client, db, sign_in, knowledge_port, monkeypatch):
    workspace = seed_workspace(db, "knowledge-search-order")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace, provider="grokbot")
    metadata = ToolHit(entry("metadata", title="100 percent ready"), lambda: "Visible metadata entry " + "x" * 155)
    body = ToolHit(entry("body", title="Literal entry"), lambda: "Body match excerpt: We are 100% ready to ship.")
    knowledge_port.tool_search.side_effect = lambda _agent, query: ToolSearch(query, [metadata, body])
    monkeypatch.setattr(config, "BOT_READ_CHARS", 285)
    headers = {grokbot_agent.KEY_HEADER: grokbot_agent.connection_key(workspace["id"], "writer@issue.test")}
    call = {"bot": cfg.agent_name, "query": "100% ready"}
    first = mcp_call(client, "/v1/mcp/grok", headers, "workspace_search_knowledge", call)["content"][0]["text"]
    assert re.findall(r"^- id ([\w-]+)", first, re.M) == ["metadata"]
    cursor = re.search(r"^Cursor: (\S+)$", first, re.M).group(1)
    second = mcp_call(client, "/v1/mcp/grok", headers, "workspace_search_knowledge",
                      {**call, "cursor": cursor})["content"][0]["text"]
    assert re.findall(r"^- id ([\w-]+)", second, re.M) == ["body"]
    assert "Body match excerpt" in second and "100% ready to ship" in second and "Cursor:" not in second
    knowledge_port.tool_search.assert_called_with(AgentReader(cfg.agent_name, "writer@issue.test"), "100% ready")


def test_dots_dispatch_asks_for_titles_only_after_the_anchor(client, db, sign_in, knowledge_port):
    workspace = seed_workspace(db, "knowledge-wake-titles")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace, provider="dots")
    db.add(Channel(workspace_id=workspace["id"], name="general", status="active", visibility="public"))
    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    message = "Read @knowledge:private-note and @knowledge:public-note"
    db.add_all([
        EventRecord(id="anchor", network_id=workspace["id"], type="workspace.message.posted", target="channel/general",
                    source=f"openagents:{cfg.agent_name}", timestamp=now - 1000, visibility="channel",
                    payload={"content": "Last answer"}),
        EventRecord(id="wake", network_id=workspace["id"], type="workspace.message.posted", target="channel/general",
                    source="human:writer@issue.test", timestamp=now, visibility="channel", payload={"content": message}),
    ])
    db.commit()
    key = dots_agent.connection_key(workspace["id"], "writer@issue.test")
    reference = grokbot_agent._sign("dots-wake", {
        "a": cfg.id, "c": "channel/general", "s": "human:writer@issue.test", "e": "wake", "ts": now, "d": 0,
        "t": now // 1000,
    })
    knowledge_port.wake_context.side_effect = lambda _name, _message, *, titles_only: (
        f"Public guide · last updated {created.isoformat()}" if titles_only else "Public guide body text"
    )
    path = f"/v1/mcp/dots/{key}"
    full = mcp_call(client, path, {}, "workspace_read_thread", {"reference": reference})
    assert not full.get("isError") and "Public guide body text" in full["content"][0]["text"]
    knowledge_port.wake_context.assert_called_once_with(cfg.agent_name, message, titles_only=False)
    incremental = mcp_call(client, path, {}, "workspace_read_thread", {"reference": reference, "until_id": "anchor"})
    assert not incremental.get("isError")
    assert f"Public guide · last updated {created.isoformat()}" in incremental["content"][0]["text"]
    assert "Public guide body text" not in incremental["content"][0]["text"]
    knowledge_port.wake_context.assert_called_with(cfg.agent_name, message, titles_only=True)
