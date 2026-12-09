"""Current bot tool wire results and durable effects on the production entries."""

import time
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import config
from app.models import Channel, ChannelMember, CloudAgentConfig, EventRecord, Node, Workspace, WorkspaceMember
from app.services import bot_issues, dots_agent, grokbot_agent
from tests.postgres_helpers import worker_pg  # noqa: F401


OWNER = "owner@bot-tools.test"
BOT = "helper"
ROOM = "channel/parity"
POSTED = "workspace.message.posted"


@pytest.fixture
def team(db, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "bot-tools-test-secret-at-least-32-bytes")
    workspace = Workspace(name="Tool parity", creator_email=OWNER, password_hash="tool-parity-token")
    db.add(workspace)
    db.flush()
    room = Channel(workspace_id=workspace.id, name="parity", title="Parity", response_mode="passive")
    db.add(room)
    db.add(WorkspaceMember(workspace_id=workspace.id, agent_name=BOT, owner_email=OWNER))
    db.flush()
    db.add(ChannelMember(channel_id=room.id, agent_name=BOT))
    db.commit()
    return workspace.id


def _bot_config(db, workspace_id, provider, *, status="active"):
    cfg = CloudAgentConfig(workspace_id=workspace_id, agent_name=BOT, provider=provider, model=provider,
                           api_key="", status=status)
    db.add(cfg)
    db.commit()
    return cfg.id


def _rpc(tool, arguments):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}


def _result(response):
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    return result["isError"], result["content"][0]["text"]


def _posts(workspace_id):
    return select(EventRecord).where(EventRecord.network_id == workspace_id, EventRecord.type == POSTED)


def test_grok_commits_contact_even_when_the_resolved_tool_refuses(db, worker_pg, team, client):
    """characterization; split in P2–P4"""
    _bot_config(db, team, "grokbot")
    key = grokbot_agent.connection_key(team, OWNER)
    headers = {grokbot_agent.KEY_HEADER: key}
    listed = client.post("/v1/mcp/grok", headers=headers, json=_rpc("workspace_list_rooms", {}))
    is_error, rooms = _result(listed)
    assert not is_error and "#Parity (parity)" in rooms
    with Session(worker_pg) as reader:
        assert reader.get(WorkspaceMember, (team, BOT)).last_heartbeat is None

    response = client.post("/v1/mcp/grok", headers=headers,
                           json=_rpc("workspace_post_reply", {"room": "parity", "text": "   "}))

    assert _result(response) == (True, "Nothing to post: text is empty.")
    with Session(worker_pg) as reader:
        assert reader.get(WorkspaceMember, (team, BOT)).last_heartbeat is not None
        assert reader.scalars(_posts(team)).all() == []


def test_dot_acknowledges_a_reply_the_cloud_guard_does_not_save(db, worker_pg, team, client, caplog):
    """characterization; split in P2–P4"""
    config_id = _bot_config(db, team, "dots")
    db.get(Workspace, team).password_hash = None
    db.commit()
    key = dots_agent.connection_key(team, OWNER)
    reference = dots_agent._sign("dots-wake", {"a": config_id, "c": ROOM, "s": f"human:{OWNER}", "t": time.time()})

    response = client.post(f"/v1/mcp/dots/{key}",
                           json=_rpc("workspace_post_reply", {"reference": reference, "text": "My answer"}))

    assert _result(response) == (False, "Posted in the thread.")
    assert "response event rejected: rejected by guard" in caplog.text
    with Session(worker_pg) as reader:
        assert reader.get(WorkspaceMember, (team, BOT)).last_heartbeat is not None
        assert reader.scalars(_posts(team)).all() == []


def test_dot_disabled_link_stops_before_the_tool_and_does_not_touch_contact(db, worker_pg, team, client):
    """characterization; split in P2–P4"""
    _bot_config(db, team, "dots", status="disabled")
    key = dots_agent.connection_key(team, OWNER)
    response = client.post(f"/v1/mcp/dots/{key}",
                           json=_rpc("workspace_post_message", {"room": "parity", "text": "Publish"}))

    assert response.status_code == 401
    assert response.json() == {"error": "unknown or revoked workspace key"}
    with Session(worker_pg) as reader:
        assert reader.get(WorkspaceMember, (team, BOT)).last_heartbeat is None
        assert reader.scalars(_posts(team)).all() == []


@pytest.mark.parametrize("bad_reference", ["expired", "another_workspace"])
def test_dot_does_not_fall_back_to_a_working_free_context_for_a_bad_reference(
    db, worker_pg, team, client, bad_reference,
):
    """characterization; split in P2–P4"""
    config_id = _bot_config(db, team, "dots")
    issued_at = time.time()
    reference_workspace_id = team
    if bad_reference == "expired":
        issued_at -= 3 * 60 * 60
    else:
        other = Workspace(name="Another workspace", creator_email=OWNER)
        db.add(other)
        db.flush()
        db.add(WorkspaceMember(workspace_id=other.id, agent_name=BOT, owner_email=OWNER))
        reference_workspace_id = other.id
        config_id = _bot_config(db, reference_workspace_id, "dots")
    key = dots_agent.connection_key(team, OWNER)
    reference = dots_agent._sign("dots-wake", {"a": config_id, "c": ROOM, "s": f"human:{OWNER}", "t": issued_at})
    free = {"bot": BOT, "room": "parity", "text": "Publish"}

    response = client.post(f"/v1/mcp/dots/{key}",
                           json=_rpc("workspace_post_reply", {**free, "reference": reference}))

    assert _result(response) == (
        True, "This reference is not yours or has expired. Call again without it: name yourself (bot) "
        "and the room, or the message you answer.",
    )
    with Session(worker_pg) as reader:
        assert reader.get(WorkspaceMember, (team, BOT)).last_heartbeat is None
        if reference_workspace_id != team:
            assert reader.get(WorkspaceMember, (reference_workspace_id, BOT)).last_heartbeat is None
        assert reader.scalars(select(EventRecord.id).where(EventRecord.type == POSTED)).all() == []

    assert _result(client.post(f"/v1/mcp/dots/{key}", json=_rpc("workspace_post_reply", free))) == (
        False, "Posted in the thread.",
    )
    with Session(worker_pg) as reader:
        assert reader.get(WorkspaceMember, (team, BOT)).last_heartbeat is not None
        assert [row.payload["content"] for row in reader.scalars(_posts(team))] == ["Publish"]


def test_signed_run_and_hosted_mcp_keep_their_wire_refusals_and_skip_contact(db, worker_pg, team, client):
    """characterization; split in P2–P4"""
    config_id = _bot_config(db, team, "openai")
    token = bot_issues.run_reference(db.get(CloudAgentConfig, config_id), ROOM, f"human:{OWNER}", None)
    auth = {"Authorization": f"Bearer {token}"}
    body = {"reference": token, "tool": "workspace_read_room", "args": {"room": "parity"}}

    read = client.post("/v1/bot-tools", json=body)
    assert read.status_code == 200, read.text
    assert read.json()["data"]["ok"] is True
    malformed = client.post("/v1/mcp/bot", headers=auth, content="{")
    assert (malformed.status_code, malformed.json()) == (
        400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
    )
    batch = client.post("/v1/mcp/bot", json=[
        {"jsonrpc": "2.0", "method": "ping"},
        _rpc("workspace_ack", {}),
    ])
    assert batch.status_code == 200 and batch.json() == [
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Unknown tool: workspace_ack"}},
    ]
    with Session(worker_pg) as reader:
        assert reader.get(WorkspaceMember, (team, BOT)).last_heartbeat is None
        assert reader.scalars(_posts(team)).all() == []


def test_connector_node_token_opens_only_the_issue_tool_catalogue(db, worker_pg, team, client):
    """characterization; split in P2–P4"""
    node = Node(workspace_id=team, node_key="bot-tools-test-device", token="bot-tools-test-node-token")
    db.add(node)
    db.flush()
    db.get(WorkspaceMember, (team, BOT)).node_id = node.id
    db.commit()
    headers = {"X-Workspace-Token": node.token}
    body = {"agent_name": BOT, "channel": "parity", "tool": "workspace_list_boards"}

    boards = client.post("/v1/bot-tools/agent", params={"network": team}, headers=headers, json=body)
    refused = client.post("/v1/bot-tools/agent", params={"network": team}, headers=headers,
                          json={**body, "tool": "workspace_read_room", "args": {"room": "parity"}})

    assert boards.status_code == 200 and boards.json()["data"]["ok"] is True
    assert (refused.status_code, refused.json()) == (422, {"detail": "Unknown tool"})
    with Session(worker_pg) as reader:
        assert reader.get(WorkspaceMember, (team, BOT)).last_heartbeat is None
        assert reader.scalars(_posts(team)).all() == []


def test_dot_no_reply_keeps_the_success_receipt_but_saves_no_post(db, worker_pg, team, client):
    """characterization; split in P2–P4"""
    _bot_config(db, team, "dots")
    key = dots_agent.connection_key(team, OWNER)
    uri = f"/v1/mcp/dots/{key}"
    quiet = client.post(uri, json=_rpc("workspace_post_reply", {"room": "parity", "text": "NO_REPLY"}))
    answer = client.post(uri, json=_rpc("workspace_post_reply", {"room": "parity", "text": "A useful answer"}))

    assert _result(quiet) == _result(answer) == (False, "Posted in the thread.")
    with Session(worker_pg) as reader:
        assert [row.payload["content"] for row in reader.scalars(_posts(team))] == ["A useful answer"]


@pytest.mark.parametrize("seen_at", ["recent", "outside_window", "beyond_scan"])
def test_dot_free_post_key_checks_only_the_recent_scan_and_ignores_changed_text(
    db, worker_pg, team, client, seen_at,
):
    """characterization; split in P2–P4"""
    _bot_config(db, team, "dots")
    key = dots_agent.connection_key(team, OWNER)
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    db.add(EventRecord(id="previous-post", network_id=team, type=POSTED, target=ROOM, source=f"openagents:{BOT}",
                       timestamp=now - (25 * 60 * 60 * 1000 if seen_at == "outside_window" else 1_000),
                       payload={"content": "Original", "message_type": "chat"}, metadata_={"post_key": "retry"},
                       visibility="channel"))
    if seen_at == "beyond_scan":
        db.add_all(EventRecord(id=f"intervening-{i}", network_id=team, type=POSTED, target=ROOM,
                               source=f"openagents:{BOT}", timestamp=now - i,
                               payload={"content": "Intervening", "message_type": "chat"}, metadata_={},
                               visibility="channel") for i in range(500))
    db.commit()

    response = client.post(f"/v1/mcp/dots/{key}",
                           json=_rpc("workspace_post_message", {"room": "parity", "text": "Changed", "key": "retry"}))

    message = ("Already posted in #Parity (parity) with this key; not posted again."
               if seen_at == "recent" else "Posted in #Parity (parity).")
    assert _result(response) == (False, message)
    with Session(worker_pg) as reader:
        contact = reader.get(WorkspaceMember, (team, BOT)).last_heartbeat
        assert (contact is None) == (seen_at == "recent")
        keyed = reader.scalars(_posts(team).where(EventRecord.metadata_["post_key"].as_string() == "retry")
                               .order_by(EventRecord.timestamp)).all()
        assert [row.payload["content"] for row in keyed] == (["Original"] if seen_at == "recent"
                                                            else ["Original", "Changed"])
