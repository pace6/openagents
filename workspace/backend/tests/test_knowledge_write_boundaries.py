"""Knowledge write routes with the driving port replaced."""

from dataclasses import replace

import pytest

from app.business.knowledge import EntryMetadata, EntryView
from app.business.knowledge_writes import BotEntryChanged, FolderMove, Refused
from app.business.owned_changes import EntryChangeKind
from app.models import Node
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.fakes.knowledge import entry
from tests.fakes.knowledge_writes import Held, knowledge_write_port  # noqa: F401
from tests.knowledge_characterization_helpers import bot_token, mcp_call, seed_bot, seed_workspace


@pytest.mark.parametrize(("method", "suffix", "missing"), [
    ("PUT", "", 404), ("DELETE", "", 404), ("POST", "/restore", 401),
])
def test_id_routes_keep_their_lookup_and_credential_order(client, db, method, suffix, missing, knowledge_write_port):
    home = seed_workspace(db, "knowledge-id-scope")
    other = seed_workspace(db, "knowledge-foreign-scope")
    db.add(Node(workspace_id=other["id"], node_key="other-device", token="node-knowledge-foreign"))
    db.commit()
    item = Held(entry("entry"))
    knowledge_write_port.locate_active.side_effect = {"entry": item}.get
    knowledge_write_port.locate_local.return_value = None
    foreign = {"X-Workspace-Token": "node-knowledge-foreign"}

    def call(key, workspace=home):
        network = {"network": workspace["id"]}
        request = {"json": network} if method in ("POST", "PUT") else {"params": network}
        return client.request(method, f"/v1/knowledge/{key}{suffix}", headers=foreign, **request)

    assert call("missing").status_code == missing
    assert call("entry").status_code == 401
    if suffix == "/restore":
        knowledge_write_port.locate_local.assert_not_called()
        assert call("entry", other).status_code == 404


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_entry_from_another_workspace_returns_not_found(client, db, knowledge_write_port, method):
    other = seed_workspace(db, "knowledge-foreign-scope")
    knowledge_write_port.locate_active.return_value = Held(entry("entry"))
    network = {"network": other["id"]}
    request = {"json": {**network, "folder_path": ""}} if method == "PUT" else {"params": network}
    result = client.request(method, "/v1/knowledge/entry", headers=machine(other), **request)
    assert result.status_code == 404


def test_create_preserves_signed_actor_and_source_and_renders_the_port_metadata(client, db, sign_in, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-identity")
    human = sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace)
    source = f"openagents:{cfg.agent_name}"
    item = replace(entry("entry", title="Signed"), created_by=source)
    knowledge_write_port.create_entry.return_value = EntryView(
        item, EntryMetadata("human:writer@issue.test", None, "private", "private", True),
    )
    result = saved(client.post("/v1/knowledge", headers={**human, **machine(workspace)}, json={
        "network": workspace["id"], "source": source, "visibility": "unknown", "title": "Signed", "content": "Body",
    }))
    assert (result["owner"], result["created_by"], result["visibility"]) == ("human:writer@issue.test", source, "private")
    _, viewer, _, draft, supplied_source = knowledge_write_port.create_entry.call_args.args
    assert (viewer.email, supplied_source, draft.visibility) == ("writer@issue.test", source, "unknown")


def test_edit_visibility_refusal_uses_the_knowledge_error_envelope(client, db, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-identity")
    knowledge_write_port.locate_active.return_value = Held(replace(entry("entry"), workspace_id=workspace["id"]))
    knowledge_write_port.edit_entry.side_effect = Refused(400, "visibility must be 'private' or 'public'")
    result = client.put("/v1/knowledge/entry", headers=machine(workspace), json={
        "network": workspace["id"], "visibility": "unknown",
    })
    assert result.status_code == 400
    assert result.json()["message"] == "visibility must be 'private' or 'public'"


def test_folder_create_keeps_plain_not_found_and_path_reply(client, db, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-folder-case")
    knowledge_write_port.create_folder.side_effect = [
        Refused(404, "Knowledge folder not found", plain=True), "root",
    ]
    fields = {"network": workspace["id"]}
    refusal = client.post("/v1/knowledge-folders", headers=machine(workspace), json={**fields, "path": "root/Child"})
    assert refusal.status_code == 404 and refusal.json() == {"detail": "Knowledge folder not found"}
    assert saved(client.post("/v1/knowledge-folders", headers=machine(workspace),
                             json={**fields, "path": "root"})) == {"path": "root"}


def test_folder_rename_reply_uses_the_port_path_and_count(client, db, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-case-rename")
    knowledge_write_port.rename_folder.side_effect = [FolderMove("root", 1), FolderMove("root", 0)]
    fields = {"network": workspace["id"], "path": "ROOT", "new_path": "root"}
    url = "/v1/knowledge-folders"
    assert saved(client.patch(url, headers=machine(workspace), json=fields)) == {"path": "root", "updated": 1}
    assert saved(client.patch(url, headers=machine(workspace), json=fields)) == {"path": "root", "updated": 0}


def test_hosted_mcp_only_treats_a_boolean_as_the_create_folder_flag(client, db, sign_in, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-former-owner")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace, owner="former@issue.test")
    item = replace(entry("entry", title="Existing placement"), folder_path="Existing")
    knowledge_write_port.bot_create.side_effect = [
        BotEntryChanged(EntryChangeKind.CREATED, item),
        Refused(404, "Refused: Call again with create_folder true"),
        Refused(403, "Refused: your owner is not one"),
    ]
    headers = {"Authorization": f"Bearer {bot_token(cfg)}"}

    def create(title, folder, flag):
        return mcp_call(client, "/v1/mcp/bot", headers, "workspace_create_knowledge", {
            "title": title, "folder": folder, "content": "Body", "create_folder": flag,
        })

    accepted = create("Existing placement", "existing", True)
    assert not accepted.get("isError") and "in Existing" in accepted["content"][0]["text"]
    string_flag = create("Missing placement", "Existing/New/Leaf", "true")
    assert string_flag["isError"] and "Call again with create_folder true" in string_flag["content"][0]["text"]
    boolean_flag = create("Missing placement", "Existing/New/Leaf", True)
    assert boolean_flag["isError"] and "your owner is not one" in boolean_flag["content"][0]["text"]
    assert [call.args[-1] for call in knowledge_write_port.bot_create.call_args_list] == [True, False, True]


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_nul_markdown_refusal_reaches_the_http_error_body(client, db, knowledge_write_port, method):
    from app.business.knowledge_writes import NulInMarkdown

    workspace = seed_workspace(db, "knowledge-nul")
    item = replace(entry("reference"), workspace_id=workspace["id"])
    knowledge_write_port.locate_active.return_value = Held(item)
    knowledge_write_port.create_entry.side_effect = knowledge_write_port.edit_entry.side_effect = NulInMarkdown()
    fields = {"network": workspace["id"], "content": "a\x00b"}
    if method == "POST":
        response = client.post("/v1/knowledge", headers=machine(workspace), json={**fields, "title": "Reference"})
    else:
        response = client.put("/v1/knowledge/reference", headers=machine(workspace), json=fields)
    assert response.status_code == 400 and "U+0000" in response.json()["message"]


def test_create_renders_description_body_and_size(client, db, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-draft")
    text = "# API Design Patterns\n\nUse REST."
    item = replace(entry("reference", slug="api-design-patterns", title="API Design Patterns"),
                   description="Common patterns", content_size=len(text.encode()))
    knowledge_write_port.create_entry.return_value = EntryView(
        item, EntryMetadata("human:user", None, "public", "public", True),
    )
    response = client.post("/v1/knowledge", headers=machine(workspace), json={
        "network": workspace["id"], "title": "API Design Patterns", "content": text,
        "description": "Common patterns", "source": "human:user",
    })
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["title"], data["slug"], data["description"], data["content"]) == (
        "API Design Patterns", "api-design-patterns", "Common patterns", text,
    )
    assert data["content_size"] > 0
    assert knowledge_write_port.create_entry.call_args.args[3].description == "Common patterns"


def test_agent_header_reaches_the_decision_log_guard(client, db, sign_in, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-decision-log")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace)
    knowledge_write_port.create_entry.side_effect = Refused(403, "Decision logs are turned off")
    response = client.post("/v1/knowledge", headers={**machine(workspace), "X-Agent-Name": cfg.agent_name}, json={
        "network": workspace["id"], "title": "Decisions for channel general", "content": "- decided",
    })
    assert response.status_code == 403
    assert "Decision logs are turned off" in response.json()["message"]
    assert knowledge_write_port.create_entry.call_args.args[1].agent_name == cfg.agent_name


@pytest.mark.parametrize(("action", "args"), [
    ("create", {"title": "NUL", "content": "a\x00b"}),
    ("update", {"id": "original", "content": "a\x00b"}),
])
def test_signed_tool_preserves_the_bad_request_for_nul_markdown(client, db, knowledge_write_port, action, args):
    from app.business.knowledge_writes import NulInMarkdown
    from tests.knowledge_characterization_helpers import bot_call

    workspace = seed_workspace(db, "knowledge-tool-nul")
    cfg = seed_bot(db, workspace)
    knowledge_write_port.bot_create.side_effect = knowledge_write_port.bot_edit.side_effect = NulInMarkdown()
    response = bot_call(client, bot_token(cfg), action, args)
    assert response.status_code == 400 and "U+0000" in response.json()["message"]


def test_deletion_response_identifies_the_trashed_entry(client, db, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-delete")
    knowledge_write_port.locate_active.return_value = Held(replace(entry("entry"), workspace_id=workspace["id"]))
    result = client.delete("/v1/knowledge/entry", headers=machine(workspace), params={"network": workspace["id"]})
    assert result.status_code == 200 and saved(result)["status"] == "deleted"


def test_restore_serializes_the_saved_folder_and_slug(client, db, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-restore")
    item = replace(entry("hidden"), workspace_id=workspace["id"], folder_path="Old/Empty", visibility="private")
    knowledge_write_port.locate_local.return_value = Held(replace(item, status="deleted"))
    knowledge_write_port.restore_entry.return_value = EntryView(
        item, EntryMetadata(item.owner, None, "private", "private", True),
    )
    response = client.post("/v1/knowledge/hidden/restore", headers=machine(workspace), json={"network": workspace["id"]})
    assert response.status_code == 200 and saved(response)["path"] == "/Old/Empty/hidden"


def test_legacy_ownerless_bot_resolves_as_machine_for_create(client, db, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-legacy", legacy_machine_access=True)
    cfg = seed_bot(db, workspace, owner=None)
    item = entry("legacy", title="Legacy")
    knowledge_write_port.create_entry.return_value = EntryView(
        item, EntryMetadata(item.owner, None, "public", "public", True),
    )
    result = saved(client.post("/v1/knowledge", headers=machine(workspace), json={
        "network": workspace["id"], "source": f"openagents:{cfg.agent_name}", "title": "Legacy", "content": "Body",
    }))
    assert result["visibility"] == "public" and result["can_manage"] is True
    assert knowledge_write_port.create_entry.call_args.args[1].machine is True


def test_hosted_mcp_keeps_nul_error_metadata(client, db, knowledge_write_port):
    from app.business.knowledge_writes import NulInMarkdown

    workspace = seed_workspace(db, "knowledge-mcp-rollback")
    cfg = seed_bot(db, workspace)
    knowledge_write_port.bot_create.side_effect = NulInMarkdown()
    result = mcp_call(client, "/v1/mcp/bot", {"Authorization": f"Bearer {bot_token(cfg)}"},
                      "workspace_create_knowledge", {
                          "title": "Bad body", "content": "a\x00b", "folder": "New/Nested", "create_folder": True,
                      })
    assert result["isError"] and result["_meta"]["status"] == 400
    assert "U+0000" in result["content"][0]["text"]


def test_signed_bot_create_and_edit_return_success(client, db, knowledge_write_port):
    from tests.knowledge_characterization_helpers import bot_call

    workspace = seed_workspace(db, "knowledge-signed-bot")
    cfg = seed_bot(db, workspace)
    item = entry("company-days", title="?????????????")
    knowledge_write_port.bot_create.return_value = BotEntryChanged(EntryChangeKind.CREATED, item)
    knowledge_write_port.bot_edit.return_value = BotEntryChanged(EntryChangeKind.UPDATED, item)
    token = bot_token(cfg)
    made = saved(bot_call(client, token, "create", {"title": "?????????????", "content": "???? 10 ??? 13 ???????"}))
    assert made["ok"] is True
    edited = saved(bot_call(client, token, "update", {"id": item.id, "content": "???? 11 ??? 13 ???????"}))
    assert edited["ok"] is True
    assert knowledge_write_port.bot_edit.call_args.args[3].content == "???? 11 ??? 13 ???????"


def test_edit_echoes_markdown_and_omits_the_old_storage_key(client, db, knowledge_write_port):
    workspace = seed_workspace(db, "knowledge-legacy-file")
    item = replace(entry("reference", title="Reference"), workspace_id=workspace["id"])
    knowledge_write_port.locate_active.return_value = Held(item)
    knowledge_write_port.edit_entry.return_value = EntryView(
        item, EntryMetadata(item.owner, None, "public", "public", True),
    )
    text = "# Markdown\n\n???????\nedited\n"
    response = client.put("/v1/knowledge/reference", headers=machine(workspace), json={
        "network": workspace["id"], "content": text,
    })
    assert response.status_code == 200
    assert saved(response)["content"] == text
    assert saved(response)["storage_key"] is None
