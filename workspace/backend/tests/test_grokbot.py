"""Grok Bot: setup, the MCP server its plugin reaches, and the wake."""

import asyncio
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config import config
from app.infrastructure.agent_runtimes import bot_call
from app.infrastructure.agent_runtimes import grokbot as grok_calls
from app.infrastructure.agent_runtimes.bot_call import AnswerTimedOut
from app.models import CloudAgentConfig, EventRecord, WorkspaceMember
from app.services import grokbot_agent as grok
from app.services.hermes_agent import AgentRunError
from tests.fakes.knowledge_writes import knowledge_write_port  # noqa: F401

WEBHOOK = "https://api2.cursor.sh/automations/webhook/routine-1"
HUMAN = "human:founder@pace6.tech"
CHANNEL = "channel/general"

@pytest.fixture(autouse=True)
def session_secret(monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "test-secret-0123456789abcdef")


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch):
    import app.services.integrations as integrations
    import app.services.push as push
    from app.read_composition import WatchFollowUpRunner
    import app.services.workflow as workflow

    monkeypatch.setattr(push, "deliver_room_push", lambda *_a, **_k: None)
    monkeypatch.setattr(workflow, "advance_workflow", lambda *_a, **_k: None)
    monkeypatch.setattr(integrations, "relay_for_event", lambda *_a, **_k: None)
    monkeypatch.setattr(WatchFollowUpRunner, "wake_watchers", lambda *_a, **_k: None)


def _headers(ws):
    return {"X-Workspace-Token": ws["token"]}


def _add_grok(client, ws, name="grok"):
    r = client.post("/v1/cloud-agents", headers=_headers(ws), json={
        "network": ws["id"], "agent_name": name, "provider": "grokbot", "model": "grokbot", "api_key": "",
    })
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _setup(client, ws, name="grok"):
    r = client.get(f"/v1/grokbot/{name}", params={"network": ws["id"]}, headers=_headers(ws))
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _mcp(client, key, method, params=None, msg_id=1):
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/v1/mcp/grok", headers={grok.KEY_HEADER: key}, json=body)


def _call(client, key, tool, arguments):
    r = _mcp(client, key, "tools/call", {"name": tool, "arguments": arguments})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_joins_without_a_key_and_hands_out_its_plugin_setup(client, workspace):
    added = _add_grok(client, workspace)
    assert added["provider"] == "grokbot"
    setup = _setup(client, workspace)
    assert setup["mcpUrl"].endswith("/v1/mcp/grok")
    assert setup["headerName"] == "x-workspace-key"
    assert setup["connectionKey"].startswith("gbk_")
    assert "@grok" in setup["routinePrompt"]
    assert "Call workspace_read_thread" in setup["routinePrompt"]
    # Added by asking a Bot in chat: the message carries the URL and the key.
    assert setup["mcpUrl"] in setup["pluginPrompt"] and setup["connectionKey"] in setup["pluginPrompt"]
    assert setup["webhookSet"] is False


def test_mcp_lists_its_tools_for_the_right_key_only(client, workspace):
    _add_grok(client, workspace)
    key = _setup(client, workspace)["connectionKey"]

    r = _mcp(client, key, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    assert r.json()["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert "no message text" in r.json()["result"]["instructions"]
    tools = {t["name"]: t for t in _mcp(client, key, "tools/list").json()["result"]["tools"]}
    assert "no message text" in tools["workspace_read_thread"]["description"]
    thread_schema = tools["workspace_read_thread"]["inputSchema"]
    assert thread_schema["properties"]["until_id"]["type"] == "string"
    assert "until_id" not in thread_schema["required"]
    names = set(tools)
    assert names == {"workspace_read_thread", "workspace_post_reply", "workspace_ack", "workspace_read_file", "workspace_room_activity", "workspace_read_room", "workspace_search_rooms", "workspace_request_approval", "workspace_check_approval",
                     "workspace_search_knowledge", "workspace_read_knowledge",
                     "workspace_create_knowledge", "workspace_update_knowledge", "workspace_delete_knowledge",
                     "workspace_list_boards", "workspace_list_issues", "workspace_update_issue", "workspace_create_issue",
                     "workspace_read_issue", "workspace_comment_issue",
                     "workspace_list_rooms", "workspace_list_people", "workspace_post_message",
                     "workspace_list_files", "workspace_upload_file", "workspace_manage_files"}
    # A notification has no answer.
    note = client.post("/v1/mcp/grok", headers={grok.KEY_HEADER: key},
                       json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert note.status_code == 202

    assert _mcp(client, key[:-2] + "xx", "tools/list").status_code == 401
    assert _mcp(client, "", "tools/list").status_code == 401
    forged = client.post("/v1/mcp/grok", headers={grok.KEY_HEADER: key, "Origin": "https://evil.example"},
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert forged.status_code == 403


def test_a_key_given_out_before_the_secret_changed_still_works(client, workspace, monkeypatch):
    # The server moved and its secret was made anew (Erawan, 2026-11-28): keys
    # signed with the old one keep working when it is kept as PREVIOUS, and
    # nothing new is signed with it.
    _add_grok(client, workspace)
    old_key = _setup(client, workspace)["connectionKey"]
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "a-new-secret-after-the-move-0123")
    assert _mcp(client, old_key, "tools/list").status_code == 401
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET_PREVIOUS", "unrelated, test-secret-0123456789abcdef")
    assert _mcp(client, old_key, "tools/list").status_code == 200
    new_key = _setup(client, workspace)["connectionKey"]
    assert new_key != old_key
    assert _mcp(client, new_key, "tools/list").status_code == 200
    # A previous secret alone never signs: without the current one, nothing does.
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET_PREVIOUS", "")
    assert _mcp(client, old_key, "tools/list").status_code == 401


def test_a_key_does_nothing_once_its_owner_has_no_grok_bot_here(client, workspace):
    _add_grok(client, workspace)
    key = _setup(client, workspace)["connectionKey"]
    r = client.delete("/v1/cloud-agents/grok", params={"network": workspace["id"]}, headers=_headers(workspace))
    assert r.status_code == 200, r.text
    assert _mcp(client, key, "ping").status_code == 401


def _route(db, name, url=WEBHOOK, key="crsr_abc"):
    cfg = db.execute(select(CloudAgentConfig).where(CloudAgentConfig.agent_name == name)).scalar_one()
    cfg.base_url, cfg.api_key = url, key
    db.commit()
    return cfg


def _wake_for(db, ws, cfg, monkeypatch):
    sent = []

    async def fake_wake(url, key, body):
        sent.append(body)

    async def answered(*_a):
        return True

    monkeypatch.setattr(grok, "_wake", fake_wake)
    monkeypatch.setattr(grok, "_wait_for_wake", answered)
    asyncio.run(grok.invoke_grokbot_agent(db, ws["id"], _trigger(db, ws), cfg, 0))
    return sent[0]


def test_one_plugin_serves_all_of_a_persons_grok_bots(client, workspace, db, monkeypatch):
    _add_grok(client, workspace, "grok-research")
    _add_grok(client, workspace, "grok-writer")
    first = _setup(client, workspace, "grok-research")
    second = _setup(client, workspace, "grok-writer")
    assert first["connectionKey"] == second["connectionKey"]
    assert first["routineName"] != second["routineName"]
    # Until the plugin has carried a call, the second Bot's setup still shows it.
    assert second["pluginUsedBy"] is None

    wake = _wake_for(db, workspace, _route(db, "grok-writer"), monkeypatch)
    posted = _call(client, first["connectionKey"], "workspace_post_reply",
                   {"reference": wake["reference"], "text": "From the writer."})
    assert posted["isError"] is False
    db.expire_all()
    reply = db.execute(select(EventRecord).where(EventRecord.source == "openagents:grok-writer")).scalar_one()
    assert reply.payload["content"] == "From the writer."
    # The call used the writer's reference: its contact, not the researcher's.
    assert _setup(client, workspace, "grok-writer")["lastContactAt"] is not None
    assert _setup(client, workspace, "grok-research")["lastContactAt"] is None
    assert _setup(client, workspace, "grok-research")["pluginUsedBy"] == "grok-writer"
    bots = {b["agentName"]: b for b in _setup(client, workspace, "grok-research")["bots"]}
    assert set(bots) == {"grok-research", "grok-writer"}
    assert bots["grok-writer"]["webhookSet"] is True and bots["grok-writer"]["lastContactAt"]
    assert bots["grok-research"]["webhookSet"] is False


def test_a_plugin_call_without_a_reference_is_nobodys_contact(client, workspace):
    _add_grok(client, workspace)
    key = _setup(client, workspace)["connectionKey"]
    assert _mcp(client, key, "ping").status_code == 200
    assert _setup(client, workspace)["lastContactAt"] is None


@pytest.mark.parametrize("url", [
    "http://api2.cursor.sh/automations/webhook/x",
    "https://10.0.0.5/automations/webhook/x",
    "https://localhost/automations/webhook/x",
    "https://erawan-api.erawan.svc.cluster.local/x",
    "https://[::1]/automations/webhook/x",
    "https://user:pw@api2.cursor.sh/automations/webhook/x",
    "",
])
def test_only_a_grok_routine_webhook_is_taken(client, workspace, url):
    _add_grok(client, workspace)
    r = client.put("/v1/grokbot/grok/routine", headers=_headers(workspace), json={
        "network": workspace["id"], "webhook_url": url, "webhook_key": "crsr_abc",
    })
    assert r.status_code == 400


@pytest.mark.parametrize("url", [
    "https://api.x.ai/v1/routines/r-1/webhook",
    "https://hooks.grok.com/routine/r-1",
])
def test_a_routine_webhook_on_any_public_host_is_taken(client, workspace, monkeypatch, url):
    # xAI's docs never name the "POST to" host, so none is assumed.
    _add_grok(client, workspace)

    async def fake_wake(url, key, body, rule):
        return None

    monkeypatch.setattr(grok, "_wake", fake_wake)
    r = client.put("/v1/grokbot/grok/routine", headers=_headers(workspace), json={
        "network": workspace["id"], "webhook_url": url, "webhook_key": "crsr_abc",
    })
    assert r.status_code == 200 and r.json()["data"]["webhookSet"] is True


@pytest.mark.parametrize("addrs", [["127.0.0.1"], ["10.1.2.3"], ["93.184.216.34", "192.168.1.9"], []])
def test_a_wake_never_goes_to_a_name_that_resolves_inside(monkeypatch, addrs):
    async def fake_resolve(host):
        return set(addrs)

    monkeypatch.setattr(grok_calls, "_resolve", fake_resolve)
    with pytest.raises(AgentRunError, match="isn't a public one"):
        asyncio.run(grok._wake("https://sneaky.example/hook", "crsr_abc", {}))


def test_saving_the_routine_wakes_it_with_a_challenge_it_can_hand_back(client, workspace, monkeypatch):
    _add_grok(client, workspace)
    sent = []

    async def fake_wake(url, key, body, rule):
        sent.append((url, key, body))

    monkeypatch.setattr(grok, "_wake", fake_wake)
    r = client.put("/v1/grokbot/grok/routine", headers=_headers(workspace), json={
        "network": workspace["id"], "webhook_url": WEBHOOK, "webhook_key": "crsr_abc",
    })
    data = r.json()["data"]
    assert data["webhookSet"] is True and data["testProblem"] is None and data["testSentAt"]
    (url, key, body), = sent
    assert (url, key) == (WEBHOOK, "crsr_abc")
    assert body["schema"] == grok.WAKE_SCHEMA and body["kind"] == "verify"

    conn = data["connectionKey"]
    ok = _call(client, conn, "workspace_ack", {"challenge": body["challenge"]})
    assert ok["isError"] is False
    bad = _call(client, conn, "workspace_ack", {"challenge": body["challenge"] + "x"})
    assert bad["isError"] is True


def test_a_refused_test_says_why(client, workspace, monkeypatch):
    _add_grok(client, workspace)

    async def refused(url, key, body, rule):
        raise AgentRunError("Grok Bot refused the routine key.")

    monkeypatch.setattr(grok, "_wake", refused)
    r = client.put("/v1/grokbot/grok/routine", headers=_headers(workspace), json={
        "network": workspace["id"], "webhook_url": WEBHOOK, "webhook_key": "crsr_abc",
    })
    assert r.json()["data"]["testProblem"] == "Grok Bot refused the routine key."


def _trigger(db, ws, content="@grok what changed?", target=CHANNEL, source=HUMAN):
    event = EventRecord(
        id=str(uuid.uuid4()), network_id=ws["id"], type="workspace.message.posted",
        source=source, target=target, payload={"content": content, "message_type": "chat"},
        metadata_={}, timestamp=1_000, visibility="channel" if target.startswith("channel/") else "direct",
    )
    db.add(event)
    db.commit()
    return {"id": event.id, "source": source, "target": target, "timestamp": 1_000,
            "payload": event.payload, "metadata": {}}


def test_a_mention_wakes_grok_which_reads_the_thread_and_answers_in_it(client, workspace, db, monkeypatch):
    _add_grok(client, workspace)
    cfg = db.execute(select(CloudAgentConfig).where(CloudAgentConfig.agent_name == "grok")).scalar_one()
    cfg.base_url, cfg.api_key = WEBHOOK, "crsr_abc"
    db.commit()
    event = _trigger(db, workspace)
    sent = []

    async def fake_wake(url, key, body):
        sent.append(body)

    async def answered(*_a):
        return True

    monkeypatch.setattr(grok, "_wake", fake_wake)
    monkeypatch.setattr(grok, "_wait_for_wake", answered)
    asyncio.run(grok.invoke_grokbot_agent(db, workspace["id"], event, cfg, 0))

    (wake,) = sent
    assert wake["kind"] == "message" and wake["agent"] == "grok"
    assert wake["message_id"] == event["id"]
    # References only: what was said goes over MCP.
    assert "what changed" not in str(wake)

    key = _setup(client, workspace)["connectionKey"]
    thread = _call(client, key, "workspace_read_thread", {"reference": wake["reference"]})
    assert thread["isError"] is False
    assert "what changed?" in thread["content"][0]["text"]
    # Pixel Team #11: what the run read stays out of its last message (the owner's notification).
    assert "End the run with one short line" in thread["content"][0]["text"]
    # Pixel Team #72: it posts only when there is a reason to, and says so either way.
    assert thread["content"][0]["text"].endswith(grok.reply_rule.thread_end("this same reference", False))

    posted = _call(client, key, "workspace_post_reply", {"reference": wake["reference"], "text": "Three things."})
    assert posted["isError"] is False
    db.expire_all()
    reply = db.execute(
        select(EventRecord).where(EventRecord.source == "openagents:grok", EventRecord.target == CHANNEL)
    ).scalar_one()
    assert reply.payload["content"] == "Three things."
    assert (reply.metadata_ or {}).get("in_reply_to") == event["id"]


def test_somebody_elses_key_cannot_use_a_reference(client, workspace, db, monkeypatch):
    _add_grok(client, workspace, "grok")
    _add_grok(client, workspace, "their-grok")
    member = db.execute(select(WorkspaceMember).where(WorkspaceMember.agent_name == "their-grok")).scalar_one()
    member.owner_email = "someone-else@pace6.tech"
    db.commit()
    wake = _wake_for(db, workspace, _route(db, "grok"), monkeypatch)

    theirs = _setup(client, workspace, "their-grok")["connectionKey"]
    assert theirs != _setup(client, workspace, "grok")["connectionKey"]
    stolen = _call(client, theirs, "workspace_post_reply", {"reference": wake["reference"], "text": "hi"})
    assert stolen["isError"] is True
    read = _call(client, theirs, "workspace_read_thread", {"reference": wake["reference"]})
    assert read["isError"] is True


@pytest.mark.parametrize("status", [200, 403], ids=["delivered-without-read-or-reply", "refused"])
def test_grok_fails_only_when_delivery_is_refused(client, workspace, db, monkeypatch, caplog, status):
    """The Grok runner: a taken wake with no read or reply by the deadline posts nothing; a refused one
    fails with the room's wording, which the hosted run posts as is (tests/unit/test_run_hosted.py)."""
    _add_grok(client, workspace)
    cfg = _route(db, "grok")
    event = _trigger(db, workspace)
    room_posts = select(EventRecord).where(
        EventRecord.network_id == workspace["id"], EventRecord.target == CHANNEL,
        EventRecord.type == "workspace.message.posted",
    )
    before = {post.id for post in db.scalars(room_posts)}
    sent = []

    def receive(request):
        sent.append(request.url)
        return httpx.Response(status)

    async def public(_host):
        return {"93.184.216.34"}

    make_client = httpx.AsyncClient
    transport = httpx.MockTransport(receive)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: make_client(transport=transport, **kwargs))
    monkeypatch.setattr(grok_calls, "_resolve", public)
    monkeypatch.setattr(grok, "_REPLY_TIMEOUT", 0)

    run = grok.invoke_grokbot_agent(db, workspace["id"], event, cfg, 0)
    with caplog.at_level("INFO", logger=grok.__name__):
        if status == 200:
            asyncio.run(run)
        else:
            with pytest.raises(AgentRunError, match="Grok Bot refused the routine key."):
                asyncio.run(run)

    assert sent == [httpx.URL(WEBHOOK)]
    assert [post for post in db.scalars(room_posts) if post.id not in before] == []
    assert ("no read or reply" in caplog.text) is (status == 200)


def _webhook(monkeypatch, answer, resolve=None):
    """Grok's webhook answering with ``answer`` (a status or an httpx error); returns what it was sent."""
    sent = []

    def receive(request):
        sent.append(request.url)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)

    async def public(_host):
        return {"93.184.216.34"}

    make_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kwargs: make_client(transport=httpx.MockTransport(receive), **kwargs))
    monkeypatch.setattr(grok_calls, "_resolve", resolve or public)
    monkeypatch.setattr(bot_call, "compute_wait", lambda retry, rule: 0)
    return sent


@pytest.mark.parametrize("answer, tries, error, said", [
    (503, 4, AgentRunError, "HTTP 503"),
    (httpx.ConnectError("refused"), 4, AgentRunError, r"Could not reach Grok Bot's routine webhook \(ConnectError\)"),
    (429, 1, AgentRunError, "HTTP 429"),
    (500, 1, AgentRunError, "HTTP 500"),
    (httpx.ReadError("cut"), 1, AgentRunError, r"Could not reach Grok Bot's routine webhook \(ReadError\)"),
    (httpx.ReadTimeout("slow"), 1, AnswerTimedOut, None),
], ids=["503", "no-connection", "429", "500", "cut-off", "not-confirmed"])
def test_a_wake_is_sent_again_only_when_grok_cannot_have_taken_it(monkeypatch, answer, tries, error, said):
    sent = _webhook(monkeypatch, answer)
    with pytest.raises(error, match=said):
        asyncio.run(grok._wake(WEBHOOK, "crsr_abc", {}))
    assert len(sent) == tries


@pytest.mark.parametrize("answer, said", [
    (503, "HTTP 503"), (httpx.ConnectError("refused"), "ConnectError"), (httpx.ReadTimeout("slow"), "ReadTimeout"),
], ids=["503", "no-connection", "no-answer"])
def test_the_setup_test_tries_once(client, workspace, monkeypatch, answer, said):
    _add_grok(client, workspace)
    sent = _webhook(monkeypatch, answer)
    r = client.put("/v1/grokbot/grok/routine", headers=_headers(workspace), json={
        "network": workspace["id"], "webhook_url": WEBHOOK, "webhook_key": "crsr_abc",
    })
    assert said in r.json()["data"]["testProblem"]
    assert len(sent) == 1


def test_a_webhook_whose_name_does_not_resolve_is_looked_up_again(monkeypatch):
    lookups = []

    async def resolve(host):
        lookups.append(host)
        if len(lookups) < 3:
            raise OSError("no such host")
        return {"93.184.216.34"}

    sent = _webhook(monkeypatch, 200, resolve)
    asyncio.run(grok._wake(WEBHOOK, "crsr_abc", {}))
    assert len(lookups) == 3 and len(sent) == 1


def test_an_unconfirmed_wake_is_said_in_the_room_and_a_later_reply_still_arrives(client, workspace, db, monkeypatch):
    """The Grok runner's outcome, the line it puts in the room, and the bot's own answer after it."""
    from app.business.hosted_run import HostedConfig, HostedItem, Unconfirmed
    from app.infrastructure.agent_runtimes.hosted_runners import CloudErrors, CloudRunners
    from app.infrastructure.postgres.conversations import open_read_scope
    from app.services import cloud_agent

    monkeypatch.setattr(cloud_agent, "SessionLocal", sessionmaker(bind=db.get_bind()))
    _add_grok(client, workspace)
    cfg = _route(db, "grok")
    _webhook(monkeypatch, httpx.ReadTimeout("slow"))
    references = []
    sign = grok._sign
    monkeypatch.setattr(grok, "_sign", lambda purpose, fields: references.append(sign(purpose, fields)) or references[-1])
    item = HostedItem(workspace["id"], _trigger(db, workspace), 0)

    async def started(_run_id):
        pass

    with open_read_scope(db, workspace["id"]):
        outcome = asyncio.run(CloudRunners().run(HostedConfig("grok", "grokbot", "grokbot", cfg), item, started,
                                                 lambda: None))
    assert outcome == Unconfirmed()
    asyncio.run(CloudErrors().post_unconfirmed(item, "grok", "Not confirmed yet."))

    reference = references[0]
    monkeypatch.setattr(grok, "_sign", sign)
    key = _setup(client, workspace)["connectionKey"]
    late = _call(client, key, "workspace_post_reply", {"reference": reference, "text": "Here it is."})
    assert late["isError"] is False
    db.expire_all()
    posts = db.scalars(select(EventRecord).where(EventRecord.source == "openagents:grok",
                                                 EventRecord.target == CHANNEL)).all()
    assert {p.payload["content"] for p in posts} == {"Not confirmed yet.", "Here it is."}


@pytest.mark.postgres  # the wait's database probe reads the JSONB in_reply_to of the bot's posts
@pytest.mark.parametrize("read", [True, False], ids=["read-mark", "missing-redis-touch"])
def test_only_a_read_or_a_reply_ends_the_wait_for_a_note(workspace, monkeypatch, read):
    """The wake's wait: with Redis down the note's touch is never seen, so it is no progress;
    the read mark still ends the wait."""
    from fastapi import HTTPException

    from app.business.room_names import ASSISTANT_ROOM_PREFIX
    from app.services import virtual_rooms

    def redis_down():
        raise HTTPException(503, "Virtual rooms are temporarily unavailable")

    monkeypatch.setattr(grok, "_REPLY_TIMEOUT", 0.2)
    monkeypatch.setattr(grok, "_POLL_SECONDS", 0.05)
    monkeypatch.setattr(virtual_rooms, "_redis", redis_down)
    fields = {"a": "cfg-1", "c": f"channel/{ASSISTANT_ROOM_PREFIX}abc-1", "s": HUMAN, "e": "evt-1", "ts": 0}
    if read:
        grok.note_read(fields)
    assert asyncio.run(grok._wait_for_wake(workspace["id"], "grok", fields)) is read


def test_a_grok_that_read_the_message_and_posted_nothing_chose_not_to_answer(client, workspace, db, monkeypatch):
    # Pixel Team #72: posting nothing is the bot's answer, not a failure to tell the room of.
    _add_grok(client, workspace)
    cfg = _route(db, "grok")
    key = _setup(client, workspace)["connectionKey"]
    async def fake_wake(url, key_, body):
        assert _call(client, key, "workspace_read_thread", {"reference": body["reference"]})["isError"] is False

    monkeypatch.setattr(grok, "_wake", fake_wake)
    event = _trigger(db, workspace)

    async def invoke():
        await asyncio.wait_for(grok.invoke_grokbot_agent(db, workspace["id"], event, cfg, 0), timeout=1)

    asyncio.run(invoke())
    db.expire_all()
    assert db.execute(select(EventRecord).where(EventRecord.source == "openagents:grok")).first() is None


def test_a_grok_without_its_webhook_says_to_finish_setup(workspace, db):
    cfg = CloudAgentConfig(workspace_id=workspace["id"], agent_name="grok", provider="grokbot",
                           model="grokbot", api_key="", base_url=None)
    db.add(cfg)
    db.commit()
    with pytest.raises(AgentRunError, match="Finish its setup"):
        asyncio.run(grok.invoke_grokbot_agent(db, workspace["id"], _trigger(db, workspace), cfg, 0))


def test_routine_refusals_are_worded_for_the_room():
    def r(code, body):
        return httpx.Response(code, json=body)

    assert "switched off" in grok_calls._refusal(r(400, {"success": False, "error": "Automation abc is disabled"}))
    assert "too many" in grok_calls._refusal(r(400, {"error": "Automation run rate limit exceeded"}))
    assert "routine key" in grok_calls._refusal(r(401, {"code": "error", "message": "Invalid API key"}))


# ---------------------------------------------------------------------------
# The team's knowledge base, read-only (app/services/bot_knowledge.py)
# ---------------------------------------------------------------------------

OWNER = "founder@pace6.tech"


def _entry(db, ws, title, text, visibility="public", owner=None):
    from app.models import KnowledgeBody, KnowledgeEntry

    entry_id = str(uuid.uuid4())
    db.add(KnowledgeEntry(id=entry_id, workspace_id=ws["id"], slug=entry_id, title=title,
                          created_by=owner or "human:someone@pace6.tech", owner=owner, visibility=visibility))
    db.flush()
    db.add(KnowledgeBody(entry_id=entry_id, content=text))
    db.commit()
    return entry_id


def _grant(db, ws, kind, rid, grantee_kind, grantee_id, rights=("read", "act")):
    from app.models import ResourceGrant

    db.add(ResourceGrant(workspace_id=ws["id"], resource_kind=kind, resource_id=rid,
                         grantee_kind=grantee_kind, grantee_id=grantee_id, rights=list(rights)))
    db.commit()


def _knowledge_setup(client, ws, db, monkeypatch):
    _add_grok(client, ws)
    member = db.execute(select(WorkspaceMember).where(WorkspaceMember.agent_name == "grok")).scalar_one()
    member.owner_email = OWNER
    db.commit()
    ids = {
        "public": _entry(db, ws, "Refund policy", "Refunds within 14 days, with the receipt."),
        "owners": _entry(db, ws, "Salary bands", "Band C pays 80k.", "private", f"human:{OWNER}"),
        "bots": _entry(db, ws, "Price list", "Hobby is 249 baht.", "private", "human:someone@pace6.tech"),
        "others": _entry(db, ws, "Board notes", "Raise in March.", "private", "human:someone@pace6.tech"),
    }
    _grant(db, ws, "knowledge", ids["bots"], "agent", "grok", ("read",))
    wake = _wake_for(db, ws, _route(db, "grok"), monkeypatch)
    key = _setup(client, ws)["connectionKey"]
    return ids, wake, key


def _found(client, key, wake, query=""):
    got = _call(client, key, "workspace_search_knowledge", {"reference": wake["reference"], "query": query})
    assert got["isError"] is False
    return got["content"][0]["text"]


def test_a_bot_only_its_owner_calls_reads_what_its_owner_may(client, workspace, db, monkeypatch):
    ids, wake, key = _knowledge_setup(client, workspace, db, monkeypatch)
    listed = _found(client, key, wake)
    assert "Refund policy" in listed and "Salary bands" in listed and "Price list" in listed
    assert "Board notes" not in listed
    # Found by what the document says, not only its title.
    assert "Refund policy" in _found(client, key, wake, "receipt")
    read = _call(client, key, "workspace_read_knowledge", {"reference": wake["reference"], "id": ids["owners"]})
    assert read["isError"] is False and "Band C pays 80k." in read["content"][0]["text"]
    hidden = _call(client, key, "workspace_read_knowledge", {"reference": wake["reference"], "id": ids["others"]})
    assert hidden["isError"] is True


def test_a_bot_others_may_call_does_not_read_its_owners_private_entries(client, workspace, db, monkeypatch):
    ids, wake, key = _knowledge_setup(client, workspace, db, monkeypatch)
    # Anyone in the room may call it now.
    _grant(db, workspace, "agent", "grok", "human", "teammate@pace6.tech")
    listed = _found(client, key, wake)
    assert "Refund policy" in listed and "Price list" in listed
    assert "Salary bands" not in listed
    read = _call(client, key, "workspace_read_knowledge", {"reference": wake["reference"], "id": ids["owners"]})
    assert read["isError"] is True
    shared = _call(client, key, "workspace_read_knowledge", {"reference": wake["reference"], "id": ids["bots"]})
    assert shared["isError"] is False and "Hobby is 249 baht." in shared["content"][0]["text"]


def test_knowledge_needs_a_fresh_reference_of_your_own(client, workspace, db, monkeypatch):
    ids, wake, key = _knowledge_setup(client, workspace, db, monkeypatch)
    stale = _call(client, key, "workspace_search_knowledge", {"reference": "nope", "query": ""})
    assert stale["isError"] is True
    _add_grok(client, workspace, "their-grok")
    member = db.execute(select(WorkspaceMember).where(WorkspaceMember.agent_name == "their-grok")).scalar_one()
    member.owner_email = "someone-else@pace6.tech"
    db.commit()
    theirs = _setup(client, workspace, "their-grok")["connectionKey"]
    stolen = _call(client, theirs, "workspace_read_knowledge", {"reference": wake["reference"], "id": ids["public"]})
    assert stolen["isError"] is True
    stolen = _call(client, theirs, "workspace_update_knowledge",
                   {"reference": wake["reference"], "id": ids["public"], "content": "Gone."})
    assert stolen["isError"] is True
    assert _call(client, key, "workspace_create_knowledge",
                 {"reference": "nope", "title": "Late", "content": "x"})["isError"] is True


# Pixel Team #67: a bot makes the folder its entry goes in.

def _team_role(db, ws, email, role):
    from app.models import User, WorkspaceMembership

    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None:
        user = User(email=email)
        db.add(user)
        db.flush()
    db.add(WorkspaceMembership(workspace_id=ws["id"], user_id=user.id, role=role))
    db.commit()


def test_grok_bot_write_parses_nested_folder_and_renders_its_saved_path(
    client, workspace, db, monkeypatch, knowledge_write_port,
):
    from dataclasses import replace

    from app.business.knowledge_writes import BotEntryChanged
    from app.business.owned_changes import EntryChangeKind
    from tests.fakes.knowledge import entry

    _, wake, key = _knowledge_setup(client, workspace, db, monkeypatch)
    item = replace(entry("sprint", title="Sprint 12"), folder_path="Pixel Team/Sprints")
    knowledge_write_port.bot_create.return_value = BotEntryChanged(EntryChangeKind.CREATED, item)
    made = _call(client, key, "workspace_create_knowledge", {
        "reference": wake["reference"], "title": "Sprint 12", "content": "Ship #67.", "folder": "Pixel Team/Sprints",
        "create_folder": True,
    })
    assert made["isError"] is False, made
    assert "in Pixel Team/Sprints" in made["content"][0]["text"]
    assert knowledge_write_port.bot_create.call_args.args[4:] == ("Pixel Team/Sprints", None, True)


# ---------------------------------------------------------------------------
# Issues (app/services/bot_issues.py)
# ---------------------------------------------------------------------------

def _issue_setup(client, ws, db, monkeypatch):
    from app.models import Channel
    _add_grok(client, ws)
    member = db.execute(select(WorkspaceMember).where(WorkspaceMember.agent_name == "grok")).scalar_one()
    member.owner_email = OWNER
    if not db.execute(select(Channel).where(Channel.workspace_id == ws["id"], Channel.name == "general")).scalar_one_or_none():
        db.add(Channel(id=str(uuid.uuid4()), workspace_id=ws["id"], name="general", title="general"))
    db.commit()
    wake = _wake_for(db, ws, _route(db, "grok"), monkeypatch)
    return wake, _setup(client, ws)["connectionKey"]


def test_a_bot_opens_an_issue_on_the_team_board_linked_to_the_thread(client, workspace, db, monkeypatch):
    from app.models import Channel, Issue, IssueThread
    wake, key = _issue_setup(client, workspace, db, monkeypatch)
    db.add(Channel(workspace_id=workspace["id"], name="owner-only", visibility="private"))
    db.commit()
    got = _call(client, key, "workspace_create_issue", {
        "reference": wake["reference"], "title": "ยอดขายตก", "description": "ดูช่อง Shopee",
        "room": "owner-only", "channel_name": "owner-only",
    })
    assert got["isError"] is False and "#1" in got["content"][0]["text"]
    db.expire_all()
    issue = db.execute(select(Issue).where(Issue.workspace_id == workspace["id"])).scalar_one()
    assert issue.board_id is None and issue.created_by == "openagents:grok" and issue.number == 1
    assert issue.participants == [{"source": "openagents:grok", "name": "grok"}] or issue.participants[0]["source"] == "openagents:grok"
    assert db.scalars(select(Channel.name).join(IssueThread).where(IssueThread.issue_id == issue.id)).all() == ["general"]


def test_a_board_is_named_and_made_only_when_asked(client, workspace, db, monkeypatch):
    from app.models import Issue, IssueBoard
    wake, key = _issue_setup(client, workspace, db, monkeypatch)
    missing = _call(client, key, "workspace_create_issue", {"reference": wake["reference"], "title": "a", "board": "Marketing"})
    assert missing["isError"] is True and "create_board" in missing["content"][0]["text"]
    made = _call(client, key, "workspace_create_issue",
                 {"reference": wake["reference"], "title": "a", "board": "Marketing", "create_board": True})
    assert made["isError"] is False and "new board" in made["content"][0]["text"]
    again = _call(client, key, "workspace_create_issue", {"reference": wake["reference"], "title": "b", "board": "marketing"})
    assert again["isError"] is False
    db.expire_all()
    (board,) = db.execute(select(IssueBoard).where(IssueBoard.workspace_id == workspace["id"])).scalars().all()
    assert board.name == "Marketing" and board.created_by == f"human:{OWNER}"
    numbers = sorted(i.number for i in db.execute(select(Issue).where(Issue.board_id == board.id)).scalars())
    assert numbers == [1, 2]
    listed = _call(client, key, "workspace_list_boards", {"reference": wake["reference"]})
    assert "Team issues" in listed["content"][0]["text"] and "Marketing" in listed["content"][0]["text"]


def test_a_bot_gives_the_issue_to_the_person_who_asked(client, workspace, db, monkeypatch):
    from app.models import Issue, User, WorkspaceMembership
    wake, key = _issue_setup(client, workspace, db, monkeypatch)
    user = db.execute(select(User).where(User.email == OWNER)).scalar_one_or_none() or User(email=OWNER)
    db.add(user)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=workspace["id"], user_id=user.id, role="member"))
    db.commit()
    nobody = _call(client, key, "workspace_create_issue", {"reference": wake["reference"], "title": "a", "assignee": "nobody@else.test"})
    assert nobody["isError"] is True
    got = _call(client, key, "workspace_create_issue", {"reference": wake["reference"], "title": "a", "assignee": "asker"})
    assert got["isError"] is False, got
    db.expire_all()
    issue = db.execute(select(Issue).where(Issue.workspace_id == workspace["id"])).scalar_one()
    assert issue.assignee == f"human:{OWNER}"
    assert {p["source"] for p in issue.participants} == {"openagents:grok", issue.assignee}


def test_issue_tools_need_a_fresh_reference(client, workspace, db, monkeypatch):
    _wake, key = _issue_setup(client, workspace, db, monkeypatch)
    assert _call(client, key, "workspace_create_issue", {"reference": "nope", "title": "x"})["isError"] is True



def test_the_setup_prompts_keep_what_the_tools_returned_out_of_the_last_message():
    """Pixel Team #11: a Grok routine's or a dot's last message is what its owner is shown."""
    from app.services import dots_agent, grokbot_agent

    assert "without repeating what the tools returned" in grokbot_agent.routine_prompt("Pace6", "kokkok")
    assert "without repeating what the tools returned" in dots_agent.subscribe_prompt("golf")


# -- Files attached to the waking message (Pixel Team #30) -------------------

def _photo(client, ws, name="lunch.png", size=(2400, 1200)):
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, "PNG")
    r = client.post("/v1/files", files={"file": (name, buf.getvalue(), "image/png")},
                    data={"network": ws["id"]}, headers=_headers(ws))
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


def _woken_on(client, workspace, db, monkeypatch, payload):
    _add_grok(client, workspace)
    cfg = db.execute(select(CloudAgentConfig).where(CloudAgentConfig.agent_name == "grok")).scalar_one()
    cfg.base_url, cfg.api_key = WEBHOOK, "crsr_abc"
    db.commit()
    event = _trigger(db, workspace, content=payload["content"])
    row = db.get(EventRecord, event["id"])
    row.payload = {**row.payload, **payload}
    db.commit()
    event["payload"] = row.payload
    sent = []

    async def fake_wake(url, key, body):
        sent.append(body)

    async def answered(*_a):
        return True

    monkeypatch.setattr(grok, "_wake", fake_wake)
    monkeypatch.setattr(grok, "_wait_for_wake", answered)
    asyncio.run(grok.invoke_grokbot_agent(db, workspace["id"], event, cfg, 0))
    return _setup(client, workspace)["connectionKey"], sent[0]["reference"]


def test_grok_reads_the_thread_then_looks_at_the_photo_attached(client, workspace, db, monkeypatch):
    import base64
    import io

    from PIL import Image

    fid = _photo(client, workspace)
    key, ref = _woken_on(client, workspace, db, monkeypatch, {
        "content": "@grok ในรูปมีอะไร",
        "attachments": [{"fileId": fid, "filename": "lunch.png", "contentType": "image/png"}],
    })
    thread = _call(client, key, "workspace_read_thread", {"reference": ref})["content"][0]["text"]
    assert f"lunch.png (image/png" in thread and f"file_id: {fid}" in thread and "workspace_read_file" in thread

    got = _call(client, key, "workspace_read_file", {"reference": ref, "file_id": fid})
    assert got["isError"] is False
    (said, image) = got["content"]
    assert "lunch.png" in said["text"] and image["type"] == "image" and image["mimeType"] == "image/jpeg"
    with Image.open(io.BytesIO(base64.b64decode(image["data"]))) as im:
        assert max(im.size) == 1600  # sent smaller than the 2400 px original


def test_grok_thread_uses_attachment_and_knowledge_rights_at_read_time(client, workspace, db, monkeypatch):
    from app.models import FileRecord, ResourceGrant

    allowed = _photo(client, workspace, name="release.png", size=(10, 10))
    hidden = _photo(client, workspace, name="private-draft.png", size=(10, 10))
    private_file = db.get(FileRecord, hidden)
    private_file.owner, private_file.visibility = "human:someone@pace6.tech", "private"
    db.commit()
    entry = _entry(db, workspace, "Release checklist", "Confirm the staging receipt.",
                   "private", "human:someone@pace6.tech")
    key, ref = _woken_on(client, workspace, db, monkeypatch, {
        "content": "@grok read the release checklist",
        "attachments": [{"fileId": allowed, "filename": "release.png", "contentType": "image/png"}],
    })

    # This permission did not exist when the webhook was sent.
    _grant(db, workspace, "knowledge", entry, "agent", "grok", ("read",))
    read = _call(client, key, "workspace_read_thread", {"reference": ref})
    assert read["isError"] is False
    (item,) = read["content"]
    text = item["text"]
    assert item["type"] == "text"
    assert "The message addressed to you:" in text and "@grok read the release checklist" in text
    assert f"release.png (image/png" in text and f"file_id: {allowed}" in text
    assert "## Release checklist\nConfirm the staging receipt." in text
    assert text.index("## Release checklist") < text.index(f"file_id: {allowed}")
    assert "private-draft.png" not in text and hidden not in text

    file_result = _call(client, key, "workspace_read_file", {"reference": ref, "file_id": hidden})
    assert file_result["isError"] is True and "private-draft" not in str(file_result)
    assert _call(client, key, "workspace_read_thread", {"reference": "forged"})["isError"] is True

    grant = db.scalar(select(ResourceGrant).where(ResourceGrant.resource_id == entry))
    db.delete(grant)
    db.commit()
    again = _call(client, key, "workspace_read_thread", {"reference": ref})
    assert again["isError"] is False
    text = again["content"][0]["text"]
    assert "Release checklist" not in text and "Confirm the staging receipt." not in text
    assert f"file_id: {allowed}" in text
    assert _call(client, key, "workspace_read_knowledge", {"reference": ref, "id": entry})["isError"] is True

def test_a_file_not_attached_to_the_waking_message_is_refused(client, workspace, db, monkeypatch):
    from app.models import FileRecord
    other = _photo(client, workspace, name="secret.png", size=(10, 10))
    # Somebody else's private file: neither attached nor the bot's to read in Files (Pixel Team #70).
    record = db.get(FileRecord, other)
    record.owner, record.visibility = "human:someone@pace6.tech", "private"
    db.commit()
    key, ref = _woken_on(client, workspace, db, monkeypatch, {"content": "@grok hi"})
    thread = _call(client, key, "workspace_read_thread", {"reference": ref})["content"][0]["text"]
    assert "workspace_read_file, this same reference" not in thread
    got = _call(client, key, "workspace_read_file", {"reference": ref, "file_id": other})
    assert got["isError"] is True and "secret" not in str(got)
    assert _call(client, key, "workspace_read_file", {"reference": "forged", "file_id": other})["isError"] is True


def test_a_reaction_wakes_grok_which_reads_it_as_feedback_and_is_not_waited_for(client, workspace, db, monkeypatch):
    """Pixel Team #21."""
    _add_grok(client, workspace)
    cfg = db.execute(select(CloudAgentConfig).where(CloudAgentConfig.agent_name == "grok")).scalar_one()
    cfg.base_url, cfg.api_key = WEBHOOK, "crsr_abc"
    db.commit()
    answer = _trigger(db, workspace, content="ยอดขาย 1.2 ล้าน", source="openagents:grok")
    trigger = {
        "id": "reaction-1", "source": HUMAN, "target": CHANNEL, "timestamp": 2_000,
        "payload": {"content": "Founder reacted 👍 to your message …"},
        "metadata": {"reaction": {"message_id": answer["id"], "emoji": "👍", "by": "founder@pace6.tech",
                                  "text": "Founder reacted 👍 to your message in this thread: \"ยอดขาย 1.2 ล้าน\""}},
    }
    sent = []

    async def fake_wake(url, key, body):
        sent.append(body)

    async def never(*_a):
        raise AssertionError("a reaction is not waited for")

    monkeypatch.setattr(grok, "_wake", fake_wake)
    monkeypatch.setattr(grok, "_wait_for_wake", never)
    asyncio.run(grok.invoke_grokbot_agent(db, workspace["id"], trigger, cfg, 0))

    (wake,) = sent
    key = _setup(client, workspace)["connectionKey"]
    thread = _call(client, key, "workspace_read_thread", {"reference": wake["reference"]})["content"][0]["text"]
    assert "A reaction to your message:\nFounder reacted 👍" in thread
    assert "otherwise post nothing" in thread and "The message addressed to you" not in thread


def test_grok_reads_the_rooms_instructions_for_it_in_the_thread(client, workspace, db, monkeypatch):
    """Pixel Team #35."""
    from app.config import config
    from app.services.thread_collaboration import save

    monkeypatch.setattr(config, "THREAD_COLLABORATION_ENABLED", True)
    key, ref = _woken_on(client, workspace, db, monkeypatch, {"content": "@grok สรุปหน่อย"})
    save(db, workspace["id"], CHANNEL[len("channel/"):], "grok", "ตอบเป็นภาษาไทยเสมอ", None, "founder@pace6.tech")
    db.commit()
    thread = _call(client, key, "workspace_read_thread", {"reference": ref})["content"][0]["text"]
    assert "Instructions for you in this room" in thread and "ตอบเป็นภาษาไทยเสมอ" in thread
    assert thread.index("ตอบเป็นภาษาไทยเสมอ") < thread.index("The message addressed to you")
