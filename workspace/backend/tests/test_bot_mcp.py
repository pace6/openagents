"""/v1/mcp/bot: the Workspace's tools over MCP for a Pixel Bot run, with the run's token."""

import asyncio
from types import SimpleNamespace

from sqlalchemy import select

from app.models import CloudAgentConfig, FileRecord
from app.services import bot_issues, hermes_agent
from tests.test_bot_files import _said, _setup_files
from tests.test_bot_post_files import _png, _posts, _room
from tests.test_grokbot import OWNER, quiet_side_effects, session_secret  # noqa: F401  (autouse fixtures)


def _rpc(client, method, params=None, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = client.post("/v1/mcp/bot", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                    headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _tool(client, token, name, args):
    reply = _rpc(client, "tools/call", {"name": name, "arguments": args}, token)
    assert "result" in reply, reply
    return reply["result"]


def _run_token(db, workspace, monkeypatch, client, event_id=None):
    _setup_files(client, workspace, db, monkeypatch)
    _room(db, workspace)
    cfg = db.execute(select(CloudAgentConfig).where(CloudAgentConfig.agent_name == "grok")).scalar_one()
    return bot_issues.run_reference(cfg, "channel/general", f"human:{OWNER}", event_id), cfg


def test_the_tools_list_without_a_run_and_take_no_reference(client):
    """The gateway's bot lists its tools when it starts, with no run going."""
    assert _rpc(client, "initialize")["result"]["serverInfo"]["name"] == "erawan-workspace"
    tools = _rpc(client, "tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"workspace_post_reply", "workspace_upload_file", "workspace_search_knowledge",
            "workspace_create_issue", "workspace_request_approval", "workspace_read_room"} <= names
    assert "workspace_ack" not in names
    for tool in tools:
        assert "reference" not in tool["inputSchema"].get("properties", {}), tool["name"]
        assert "reference" not in tool["inputSchema"].get("required", []), tool["name"]
    assert client.get("/v1/mcp/bot").status_code == 405


def test_a_call_needs_a_live_runs_token(client, workspace, db, monkeypatch):
    token, _ = _run_token(db, workspace, monkeypatch, client)
    refused = _tool(client, None, "workspace_list_files", {})
    assert refused["isError"] is True and "token" in _said(refused)
    forged = _tool(client, token[:-2] + "xx", "workspace_list_files", {})
    assert forged["isError"] is True
    assert _tool(client, token, "workspace_list_files", {"folder": "Reports"})["isError"] is False
    unknown = _rpc(client, "tools/call", {"name": "workspace_ack", "arguments": {}}, token)
    assert unknown["error"]["code"] == -32602


def test_a_pixel_bot_uploads_a_file_and_posts_it_with_its_answer(client, workspace, db, monkeypatch):
    """2026-12-03: pixa made a video and could not get it into the room."""
    token, _ = _run_token(db, workspace, monkeypatch, client, event_id="evt-ask")
    saved = _tool(client, token, "workspace_upload_file", {"name": "intro.png", "base64": _png()})
    assert saved["isError"] is False, saved
    photo = db.execute(select(FileRecord).where(FileRecord.filename.like("%intro.png"))).scalar_one()
    posted = _tool(client, token, "workspace_post_reply", {"text": "วิดีโอครับ", "files": [photo.id]})
    assert posted["isError"] is False and "with 1 file" in _said(posted), posted
    (msg,) = _posts(db)
    assert msg.payload["content"] == "วิดีโอครับ"
    assert [a["fileId"] for a in msg.payload["attachments"]] == [photo.id]
    assert (msg.metadata_ or {}).get("in_reply_to") == "evt-ask"


def test_the_runs_own_answer_is_not_posted_again_after_the_bot_posted(client, workspace, db, monkeypatch):
    token, _ = _run_token(db, workspace, monkeypatch, client, event_id="evt-ask")
    assert _tool(client, token, "workspace_post_reply", {"text": "ส่งแล้ว"})["isError"] is False
    event = {"id": "evt-ask", "source": f"human:{OWNER}", "target": "channel/general", "payload": {"content": "x"}}
    target = hermes_agent.RunTarget(root="https://gateway.test/v1", api_key="k", run_mcp={"name": "workspace"})
    asyncio.run(hermes_agent.deliver_answer(db, workspace["id"], event, SimpleNamespace(agent_name="grok"), 0,
                                            target, "ส่งแล้วครับ", []))
    assert [m.payload["content"] for m in _posts(db)] == ["ส่งแล้ว"]
    # Without an MCP run the answer is posted as always.
    other = hermes_agent.RunTarget(root="https://gateway.test/v1", api_key="k")
    asyncio.run(hermes_agent.deliver_answer(db, workspace["id"], {**event, "id": "evt-2"},
                                            SimpleNamespace(agent_name="grok"), 0, other, "คำตอบ", []))
    assert [m.payload["content"] for m in _posts(db)] == ["ส่งแล้ว", "คำตอบ"]


def _run_start(monkeypatch, db, workspace, caps):
    """The body a Pixel Bot run starts with, its gateway answering ``caps``."""
    import time

    from app.services import changbot_agent, cloud_agent
    from tests.test_room_roster import SOMYING, _human
    from tests.test_room_roster import _room as sales

    bodies = []

    class Resp:
        status_code = 202

        def json(self):
            return {"run_id": "r1"}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            bodies.append(json)
            return Resp()

    async def follow(*a, **k):
        return ("completed", "ok", None)

    async def fake_caps(target):
        return caps

    async def fake_post(*a, **k):
        return None

    monkeypatch.setattr(hermes_agent.httpx, "AsyncClient", Client)
    monkeypatch.setattr(hermes_agent, "_follow_stream", follow)
    monkeypatch.setattr(hermes_agent, "capabilities", fake_caps)
    monkeypatch.setattr(cloud_agent, "_post_response", fake_post)
    sales(db, workspace)
    source, metadata = _human(SOMYING)
    event = {"id": "evt-9", "source": source, "target": "channel/sales", "metadata": metadata,
             "payload": {"content": "@nok สถานะ"}, "timestamp": int(time.time() * 1000)}
    cfg = SimpleNamespace(agent_name="nok", api_key="pbc_token", id="cfg-1")
    asyncio.run(changbot_agent.invoke_changbot_agent(db, workspace["id"], event, cfg, 0))
    (body,) = bodies
    return body


def test_a_gateway_that_takes_mcp_gets_the_url_and_the_runs_token(workspace, db, monkeypatch):
    from app.services.grokbot_agent import _unsign
    body = _run_start(monkeypatch, db, workspace, {"mcp": True, "context": True})
    assert body["mcp"]["name"] == "workspace" and body["mcp"]["url"].endswith("/v1/mcp/bot")
    token = body["mcp"]["headers"]["Authorization"].removeprefix("Bearer ")
    fields = _unsign(bot_issues.RUN_PURPOSE, token, bot_issues.RUN_AGE)
    assert fields["c"] == "channel/sales" and fields["e"] == "evt-9"
    assert "[Workspace tools]" in body["context"] and "workspace_issue" not in body["context"]


def test_a_gateway_without_mcp_keeps_the_workspace_issue_tool(workspace, db, monkeypatch):
    body = _run_start(monkeypatch, db, workspace, {"context": True})
    assert "mcp" not in body
    assert "workspace_issue tool" in body["context"]
