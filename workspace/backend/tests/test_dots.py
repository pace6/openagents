"""ChatGPT dots: setup, the MCP server with MCP Events, and the wake."""

import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.config import config
from app.models import CloudAgentConfig, EventRecord, WorkspaceMember
from app.services import cloud_agent
from app.services import dots_agent as dots
from app.services import grokbot_agent as grok
from app.services.hermes_agent import AgentRunError
from tests.characterization_helpers import sign_in  # noqa: F401

CALLBACK = "https://chatgpt.com/backend-api/mcp-events/callback_123"
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
HUMAN = "human:founder@pace6.tech"
CHANNEL = "channel/general"
UNKNOWN_UNTIL_NOTICE = "until_id is not a message in this thread; this is the full page."
THREAD_FILES_HEADING = "Files attached to the message addressed to you"


@pytest.fixture(autouse=True)
def session_secret(monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "test-secret-0123456789abcdef")


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch):
    import app.services.integrations as integrations
    import app.services.push as push
    from app.read_composition import WatchFollowUpRunner
    import app.services.workflow as workflow

    monkeypatch.setattr(push, "fanout_for_event", lambda *_a, **_k: None)
    monkeypatch.setattr(workflow, "advance_workflow", lambda *_a, **_k: None)
    monkeypatch.setattr(integrations, "relay_for_event", lambda *_a, **_k: None)
    monkeypatch.setattr(WatchFollowUpRunner, "wake_watchers", lambda *_a, **_k: None)


class FakeChatGPT:
    """The callback end: echoes challenges, keeps the events it was handed."""

    def __init__(self, status=200, echo=True):
        self.status, self.echo = status, echo
        self.posts = []

    async def __call__(self, url, secret, sub_id, msg_id, body):
        sent = json.loads(body)
        self.posts.append({"url": url, "secret": secret, "sub": sub_id, "id": msg_id, "body": sent})
        if sent.get("type") == "verification":
            return httpx.Response(200, json={"challenge": sent["challenge"] if self.echo else "nope"})
        return httpx.Response(self.status)

    @property
    def events(self):
        return [p["body"] for p in self.posts if p["body"].get("name") == dots.EVENT_NAME]


@pytest.fixture
def chatgpt(monkeypatch):
    fake = FakeChatGPT()
    monkeypatch.setattr(dots, "_post", fake)
    return fake


def _headers(ws):
    return {"X-Workspace-Token": ws["token"]}


def _add_dot(client, ws, name="dot"):
    r = client.post("/v1/cloud-agents", headers=_headers(ws), json={
        "network": ws["id"], "agent_name": name, "provider": "dots", "model": "dots", "api_key": "",
    })
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _setup(client, ws, name="dot"):
    r = client.get(f"/v1/dots/{name}", params={"network": ws["id"]}, headers=_headers(ws))
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _key(setup):
    return setup["pluginUrl"].rsplit("/", 1)[1]


def _mcp(client, key, method, params=None, msg_id=1, headers=None):
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post(f"/v1/mcp/dots/{key}", json=body, headers=headers or {})


def _subscribe(client, key, bot="dot", url=CALLBACK, secret=SECRET, **extra):
    return _mcp(client, key, "events/subscribe", {
        "name": "message.created", "arguments": {"bot": bot},
        "delivery": {"mode": "webhook", "url": url, "secret": secret}, "cursor": None, **extra,
    }).json()


def _call(client, key, tool, arguments):
    r = _mcp(client, key, "tools/call", {"name": tool, "arguments": arguments})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _trigger(db, ws, content="@dot what changed?", target=CHANNEL, source=HUMAN):
    event = EventRecord(
        id=str(uuid.uuid4()), network_id=ws["id"], type="workspace.message.posted",
        source=source, target=target, payload={"content": content, "message_type": "chat"},
        metadata_={}, timestamp=1_000, visibility="channel" if target.startswith("channel/") else "direct",
    )
    db.add(event)
    db.commit()
    return {"id": event.id, "source": source, "target": target, "timestamp": 1_000,
            "payload": event.payload, "metadata": {}}


def _room_post_ids(db, workspace):
    return set(db.scalars(select(EventRecord.id).where(
        EventRecord.network_id == workspace["id"], EventRecord.target == CHANNEL,
        EventRecord.type == "workspace.message.posted",
    )))


def _cfg(db, name="dot"):
    db.expire_all()
    return db.execute(select(CloudAgentConfig).where(CloudAgentConfig.agent_name == name)).scalar_one()


def test_joins_without_a_key_and_hands_out_a_plugin_url_and_subscribe_message(client, workspace):
    added = _add_dot(client, workspace)
    assert added["provider"] == "dots"
    setup = _setup(client, workspace)
    assert "/v1/mcp/dots/dtk_" in setup["pluginUrl"]
    assert 'bot = "dot"' in setup["subscribePrompt"] and "message.created" in setup["subscribePrompt"]
    assert "data.text" in setup["subscribePrompt"] and "stop without reading" in setup["subscribePrompt"]
    assert "data.text_truncated is true" in setup["subscribePrompt"]
    assert "a person or a bot" in setup["subscribePrompt"]
    assert setup["subscribed"] is False and setup["lastContactAt"] is None


def test_mcp_advertises_events_and_tools_for_the_right_key_only(client, workspace):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))

    init = _mcp(client, key, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}).json()
    assert init["result"]["capabilities"] == {"tools": {"listChanged": False}, "events": {}}
    instructions = init["result"]["instructions"]
    assert "data.text" in instructions and "stop without reading" in instructions
    assert "data.from_kind" in instructions and "data.text_truncated is true" in instructions
    listed = {t["name"]: t for t in _mcp(client, key, "tools/list").json()["result"]["tools"]}
    assert "when you need more context" in listed["workspace_read_thread"]["description"]
    assert "data.text_truncated is true" in listed["workspace_read_thread"]["description"]
    thread_schema = listed["workspace_read_thread"]["inputSchema"]
    assert thread_schema["properties"]["until_id"] == {
        "type": "string",
        "description": "the id of the newest message you already have from an earlier read of this thread; "
                       "pass it to get only newer messages",
    }
    assert "until_id" not in thread_schema["required"]
    tools = set(listed)
    # Pixel Team #67: a dot makes the folder its entry goes in.
    for tool in ("workspace_create_knowledge", "workspace_update_knowledge"):
        assert listed[tool]["inputSchema"]["properties"]["create_folder"]["type"] == "boolean"
    assert tools == {"workspace_read_thread", "workspace_post_reply", "workspace_ack", "workspace_read_file", "workspace_room_activity", "workspace_read_room", "workspace_search_rooms", "workspace_request_approval", "workspace_check_approval",
                     "workspace_search_knowledge", "workspace_read_knowledge",
                     "workspace_create_knowledge", "workspace_update_knowledge", "workspace_delete_knowledge",
                     "workspace_list_boards", "workspace_list_issues", "workspace_update_issue", "workspace_create_issue",
                     "workspace_read_issue", "workspace_comment_issue",
                     "workspace_list_rooms", "workspace_post_message",
                     "workspace_list_files", "workspace_upload_file", "workspace_manage_files"}
    (event,) = _mcp(client, key, "events/list").json()["result"]["events"]
    assert event["name"] == "message.created" and event["delivery"] == ["webhook"]
    assert event["inputSchema"]["required"] == ["bot"]
    payload = event["payloadSchema"]["properties"]
    assert payload["text_truncated"]["type"] == "boolean"
    assert payload["from_kind"]["enum"] == ["person", "bot"]
    assert "reply only when called for" in payload["reference"]["description"]

    assert _mcp(client, key[:-2] + "xx", "tools/list").status_code == 401
    assert _mcp(client, "gbk_x", "tools/list").status_code == 401
    forged = _mcp(client, key, "tools/list", headers={"Origin": "https://evil.example"})
    assert forged.status_code == 403


def test_subscribing_proves_the_callback_then_stores_it(client, workspace, chatgpt):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    result = _subscribe(client, key, ttlMs=3_600_000)["result"]
    assert result["id"].startswith("sub_") and result["cursor"] is None and result["truncated"] is False
    assert result["refreshBefore"].endswith("Z")
    (challenge,) = chatgpt.posts
    assert challenge["body"]["type"] == "verification" and challenge["id"].startswith("msg_verification_")
    assert challenge["sub"] == result["id"]
    setup = _setup(client, workspace)
    assert setup["subscribed"] is True and setup["subscribedUntil"] and setup["lastContactAt"]

    # A refresh with the same callback and secret is not challenged again, and
    # keeps the same id.
    again = _subscribe(client, key)["result"]
    assert again["id"] == result["id"] and len(chatgpt.posts) == 1


def test_a_callback_that_does_not_echo_is_refused(client, workspace, monkeypatch):
    monkeypatch.setattr(dots, "_post", FakeChatGPT(echo=False))
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    error = _subscribe(client, key)["error"]
    assert error["code"] == -32015 and error["data"]["reason"] == "challenge_failed"
    assert _setup(client, workspace)["subscribed"] is False


@pytest.mark.parametrize("bad", [
    {"bot": "nobody"},
    {"url": "http://chatgpt.com/cb"},
    {"url": "https://chatgpt.com:8443/cb"},
    {"secret": "whsec_" + base64.b64encode(b"short").decode()},
    {"secret": "not-a-secret"},
    {"ttlMs": 5},
])
def test_bad_subscriptions_are_invalid_params(client, workspace, chatgpt, bad):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    error = _subscribe(client, key, **bad)["error"]
    assert error["code"] == -32602
    assert chatgpt.posts == []


def test_unsubscribe_stops_delivery(client, workspace, chatgpt, db):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _subscribe(client, key)
    r = _mcp(client, key, "events/unsubscribe", {
        "name": "message.created", "arguments": {"bot": "dot"}, "delivery": {"mode": "webhook", "url": CALLBACK},
    }).json()
    assert r["result"] == {}
    assert _setup(client, workspace)["subscribed"] is False
    with pytest.raises(AgentRunError, match="isn't subscribed"):
        asyncio.run(dots.invoke_dots_agent(db, workspace["id"], _trigger(db, workspace), _cfg(db), 0))


def test_a_mention_is_an_event_the_dot_answers_through_its_tools(client, workspace, chatgpt, db, monkeypatch):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    sub_id = _subscribe(client, key)["result"]["id"]
    event = _trigger(db, workspace)

    async def answered(*_a):
        return True

    monkeypatch.setattr(grok, "_wait_for_wake", answered)
    asyncio.run(dots.invoke_dots_agent(db, workspace["id"], event, _cfg(db), 0))

    (sent,) = chatgpt.events
    post = chatgpt.posts[-1]
    assert post["url"] == CALLBACK and post["secret"] == SECRET and post["sub"] == sub_id
    assert post["id"] == sent["eventId"] and sent["cursor"] is None
    data = sent["data"]
    assert data["kind"] == "message" and data["bot"] == "dot" and "what changed?" in data["text"]
    assert data["from_kind"] == "person" and data["text_truncated"] is False

    thread = _call(client, key, "workspace_read_thread", {"reference": data["reference"]})
    assert thread["isError"] is False and "what changed?" in thread["content"][0]["text"]
    posted = _call(client, key, "workspace_post_reply", {"reference": data["reference"], "text": "Three things."})
    assert posted["isError"] is False
    db.expire_all()
    reply = db.execute(
        select(EventRecord).where(EventRecord.source == "openagents:dot", EventRecord.target == CHANNEL)
    ).scalar_one()
    assert reply.payload["content"] == "Three things."
    assert (reply.metadata_ or {}).get("in_reply_to") == event["id"]


def test_signed_dot_reply_in_a_dm_saves_a_correlated_answer(client, workspace, chatgpt, db, monkeypatch):

    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _subscribe(client, key)
    event = _trigger(db, workspace, content="Private question", target="openagents:dot")

    async def acknowledged(*args):
        return True

    def unexpected_opaque_event(*args):
        pytest.fail("signed DM reply reached the opaque-event operation")

    monkeypatch.setattr(grok, "_wait_for_wake", acknowledged)
    monkeypatch.setattr("app.routers.events.record_network_event", unexpected_opaque_event)
    asyncio.run(dots.invoke_dots_agent(db, workspace["id"], event, _cfg(db), 0))
    reference = chatgpt.events[-1]["data"]["reference"]

    posted = _call(client, key, "workspace_post_reply", {"reference": reference, "text": "Private answer."})
    assert posted["isError"] is False
    assert posted["content"][0]["text"] == "Posted in the thread."
    reply = db.scalars(select(EventRecord).where(EventRecord.source == "openagents:dot",
                                                EventRecord.target == HUMAN)).one()
    assert reply.visibility == "direct"
    assert reply.payload["content"] == "Private answer."
    assert reply.metadata_["in_reply_to"] == event["id"]


def test_signed_dot_thread_read_translates_the_dm_port_page(client, workspace, chatgpt, db, monkeypatch):
    from app.boundary import conversations
    from app.business.conversations import DirectHistory, Message, Page

    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _subscribe(client, key)
    event = _trigger(db, workspace, content="Private question", target="openagents:dot")

    async def acknowledged(*args):
        return True

    monkeypatch.setattr(grok, "_wait_for_wake", acknowledged)
    asyncio.run(dots.invoke_dots_agent(db, workspace["id"], event, _cfg(db), 0))
    reference = chatgpt.events[-1]["data"]["reference"]
    calls = []
    operations, open_scope = conversations._binding

    class ReadPort:
        def plan_thread_history(self, *args):
            return operations.plan_thread_history(*args)

        def read_dm(self, request):
            calls.append(request)
            return Page([Message("from-read-port", workspace["id"], "workspace.message.posted", HUMAN,
                                 "openagents:dot", 123, {"content": "Context from the driving port"}, {}, "direct")])

    monkeypatch.setattr(conversations, "_binding", (ReadPort(), open_scope))
    result = _call(client, key, "workspace_read_thread", {"reference": reference})
    assert result["isError"] is False
    assert "Context from the driving port" in result["content"][0]["text"]
    (request,) = calls
    assert isinstance(request, DirectHistory)
    assert (request.sender, request.recipient, request.window.exclude_message) == (HUMAN, "openagents:dot", event["id"])


def test_a_dot_that_read_the_message_and_posted_nothing_chose_not_to_answer(client, workspace, chatgpt, db, monkeypatch):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _subscribe(client, key)

    deliver = dots._deliver

    async def deliver_and_read(session, cfg, data):
        await deliver(session, cfg, data)
        db.expire_all()
        assert db.get(WorkspaceMember, (workspace["id"], "dot")).busy_channels == ["general"]
        assert _call(client, key, "workspace_read_thread", {"reference": data["reference"]})["isError"] is False

    monkeypatch.setattr(dots, "_deliver", deliver_and_read)
    event = _trigger(db, workspace)
    event["metadata"]["target_agents"] = ["dot"]

    async def invoke():
        await asyncio.wait_for(cloud_agent._invoke_cloud_agents(workspace["id"], event), timeout=1)

    asyncio.run(invoke())
    db.expire_all()
    assert db.get(WorkspaceMember, (workspace["id"], "dot")).busy_channels == []
    assert _posts(db) == []


def test_a_delivered_dot_wake_without_a_read_or_reply_posts_nothing(client, workspace, chatgpt, db, monkeypatch, caplog):
    _add_dot(client, workspace)
    _subscribe(client, _key(_setup(client, workspace)))
    event = _trigger(db, workspace)
    event["metadata"]["target_agents"] = ["dot"]
    before = _room_post_ids(db, workspace)
    monkeypatch.setattr(grok, "_REPLY_TIMEOUT", 0)

    with caplog.at_level("INFO", logger=dots.__name__):
        asyncio.run(cloud_agent.invoke_cloud_agents(workspace["id"], event))

    (sent,) = chatgpt.events
    assert sent["data"]["text"] == event["payload"]["content"]
    assert _room_post_ids(db, workspace) == before
    assert "no read or reply" in caplog.text


@pytest.mark.parametrize(("source", "text", "kind", "truncated"), [
    pytest.param(HUMAN, "a" * 4001, "person", True, id="long-person-message"),
    pytest.param("openagents:reviewer", "@dot any changes?", "bot", False, id="short-bot-message"),
])
def test_dot_wake_identifies_sender_kind_and_truncation(client, workspace, chatgpt, db, monkeypatch,
                                                       source, text, kind, truncated):
    _add_dot(client, workspace)
    _subscribe(client, _key(_setup(client, workspace)))
    event = _trigger(db, workspace, source=source, content=text)
    monkeypatch.setattr(grok, "_wait_for_wake", AsyncMock(return_value=True))

    asyncio.run(dots.invoke_dots_agent(db, workspace["id"], event, _cfg(db), 0))

    (sent,) = chatgpt.events
    assert sent["data"]["text"] == text[:4000]
    assert sent["data"]["text_truncated"] is truncated
    assert sent["data"]["from_kind"] == kind


def test_a_delivered_dot_reaction_does_not_wait_or_post(client, workspace, chatgpt, db, monkeypatch):
    _add_dot(client, workspace)
    _subscribe(client, _key(_setup(client, workspace)))
    previous = _trigger(db, workspace, source="openagents:dot", content="Reviewed the changes.")
    event = _trigger(db, workspace, content="Founder reacted 👍")
    event["metadata"] = {
        "target_agents": ["dot"],
        "reaction": {"message_id": previous["id"], "text": event["payload"]["content"]},
    }
    before = _room_post_ids(db, workspace)
    wait_for_wake = AsyncMock(return_value=False)
    monkeypatch.setattr(grok, "_wait_for_wake", wait_for_wake)

    asyncio.run(cloud_agent.invoke_cloud_agents(workspace["id"], event))

    (sent,) = chatgpt.events
    assert sent["data"]["text"] == "Founder reacted 👍"
    wait_for_wake.assert_not_awaited()
    assert _room_post_ids(db, workspace) == before


@pytest.mark.parametrize("reaction", [False, True], ids=["message", "reaction"])
def test_dot_delivery_refusal_only_posts_an_error_for_a_message(client, workspace, chatgpt, db, monkeypatch, reaction):
    _add_dot(client, workspace)
    _subscribe(client, _key(_setup(client, workspace)))
    chatgpt.status = 403
    event = _trigger(db, workspace)
    event["metadata"]["target_agents"] = ["dot"]
    if reaction:
        event["metadata"]["reaction"] = {"message_id": event["id"], "text": "Founder reacted 👍"}
    monkeypatch.setattr(grok, "_REPLY_TIMEOUT", 0)

    asyncio.run(cloud_agent.invoke_cloud_agents(workspace["id"], event))

    assert len(chatgpt.events) == 1
    if reaction:
        assert _posts(db) == []
    else:
        (error,) = _posts(db)
        assert "ChatGPT did not take the message for the dot (HTTP 403)." in error.payload["content"]


def test_a_referenced_post_in_another_room_satisfies_the_wake(client, workspace, chatgpt, db, monkeypatch):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _subscribe(client, key)
    _room(db, workspace, name="bot-room", title="BotChannel", bots=("dot",))
    trigger = _trigger(db, workspace)
    deliver = dots._deliver

    async def deliver_and_post(session, cfg, data):
        await deliver(session, cfg, data)
        args = {"room": "bot-room", "text": "Continuing here.", "reference": data["reference"]}
        denied = _call(client, key, "workspace_post_message", {**args, "bot": "different"})
        assert denied["isError"] is True
        assert _call(client, key, "workspace_post_message", args)["isError"] is False

    monkeypatch.setattr(dots, "_deliver", deliver_and_post)

    async def invoke():
        await asyncio.wait_for(dots.invoke_dots_agent(db, workspace["id"], trigger, _cfg(db), 0), timeout=1)

    asyncio.run(invoke())
    (post,) = _posts(db, target="channel/bot-room")
    assert post.metadata_["in_reply_to"] == trigger["id"]
    assert _posts(db) == []


def test_a_grok_reference_or_key_does_not_work_here(client, workspace, chatgpt, db):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    grok_ref = grok._sign("grokbot-wake", {"a": _cfg(db).id, "c": CHANNEL, "t": 9_999_999_999})
    assert _call(client, key, "workspace_post_reply", {"reference": grok_ref, "text": "x"})["isError"] is True


def test_somebody_elses_key_cannot_subscribe_or_use_a_reference(client, workspace, chatgpt, db, monkeypatch):
    _add_dot(client, workspace, "dot")
    _add_dot(client, workspace, "their-dot")
    member = db.execute(select(WorkspaceMember).where(WorkspaceMember.agent_name == "their-dot")).scalar_one()
    member.owner_email = "someone-else@pace6.tech"
    db.commit()
    mine, theirs = _key(_setup(client, workspace, "dot")), _key(_setup(client, workspace, "their-dot"))
    assert mine != theirs
    assert _subscribe(client, theirs, bot="dot")["error"]["code"] == -32602

    _subscribe(client, mine)

    async def answered(*_a):
        return True

    monkeypatch.setattr(grok, "_wait_for_wake", answered)
    asyncio.run(dots.invoke_dots_agent(db, workspace["id"], _trigger(db, workspace), _cfg(db), 0))
    ref = chatgpt.events[0]["data"]["reference"]
    assert _call(client, theirs, "workspace_post_reply", {"reference": ref, "text": "hi"})["isError"] is True


def test_the_test_button_sends_a_challenge_the_dot_hands_back(client, workspace, chatgpt):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    r = client.post("/v1/dots/dot/test", headers=_headers(workspace), json={"network": workspace["id"]})
    assert r.status_code == 400 and "isn't subscribed" in r.json()["message"]

    _subscribe(client, key)
    r = client.post("/v1/dots/dot/test", headers=_headers(workspace), json={"network": workspace["id"]})
    assert r.status_code == 200, r.text
    (sent,) = chatgpt.events
    assert sent["data"]["kind"] == "verify"
    assert _call(client, key, "workspace_ack", {"challenge": sent["data"]["challenge"]})["isError"] is False
    assert _call(client, key, "workspace_ack", {"challenge": sent["data"]["challenge"] + "x"})["isError"] is True


def test_a_gone_subscription_is_dropped(client, workspace, chatgpt, db):
    _add_dot(client, workspace)
    _subscribe(client, _key(_setup(client, workspace)))
    chatgpt.status = 410
    with pytest.raises(AgentRunError, match="isn't subscribed"):
        asyncio.run(dots.send_verify(db, _cfg(db)))
    assert _setup(client, workspace)["subscribed"] is False


def test_signature_is_standard_webhooks():
    body = b'{"a":1}'
    sig = dots._signature(SECRET, "evt_1", 1700000000, body)
    expected = base64.b64encode(
        hmac.new(b"k" * 32, b"evt_1.1700000000." + body, hashlib.sha256).digest()
    ).decode()
    assert sig == "v1," + expected


# ── A new post in a room, not an answer (Pace6 issue #7) ─────────────────────

def _room(db, ws, name="general", title="Bug Report", bots=("dot",)):
    from app.models import Channel, ChannelMember

    channel = Channel(workspace_id=ws["id"], name=name, title=title, status="active")
    db.add(channel)
    db.flush()
    for bot in bots:
        db.add(ChannelMember(channel_id=channel.id, agent_name=bot))
    db.commit()
    return channel


def _posts(db, source="openagents:dot", target=CHANNEL):
    db.expire_all()
    return db.execute(
        select(EventRecord).where(EventRecord.source == source, EventRecord.target == target)
    ).scalars().all()


def test_a_dot_posts_a_new_message_in_a_room_it_is_in(client, workspace, db, monkeypatch):
    from unittest.mock import Mock

    from app.services import cloud_agent

    dispatch = Mock()
    monkeypatch.setattr(cloud_agent._cloud_executor, "submit", dispatch)
    _add_dot(client, workspace)
    _add_dot(client, workspace, "golf")
    key = _key(_setup(client, workspace))
    _room(db, workspace, bots=("dot", "golf"))

    rooms = _call(client, key, "workspace_list_rooms", {"bot": "dot"})
    assert rooms["isError"] is False and "#Bug Report (general)" in rooms["content"][0]["text"]

    posted = _call(client, key, "workspace_post_message",
                   {"bot": "dot", "room": "#bug report", "text": "Nightly report: 2 failures. @golf look?", "key": "r-1"})
    assert posted["isError"] is False, posted
    (msg,) = _posts(db)
    assert msg.payload["content"].startswith("Nightly report")
    meta = msg.metadata_ or {}
    assert meta.get("explicit_targets") == ["golf"] and meta.get("post_key") == "r-1"
    assert "in_reply_to" not in meta
    dispatch.assert_called_once()
    assert dispatch.call_args.args[2]["metadata"]["target_agents"] == ["golf"]


def test_at_bots_in_a_post_calls_every_other_bot_in_the_room(client, workspace, db, monkeypatch):
    """Pixel Team #53: @bots (or @บอท) calls the room's bots, not its people."""
    from unittest.mock import Mock

    from app.services import cloud_agent

    monkeypatch.setattr(cloud_agent._cloud_executor, "submit", Mock())
    for name in ("dot", "golf", "kokkok"):
        _add_dot(client, workspace, name)
    key = _key(_setup(client, workspace))
    _room(db, workspace, bots=("dot", "golf", "kokkok"))
    for text, called in (("@bots ช่วยตามลูกพี่ด้วย", {"golf", "kokkok"}),
                         ("@บอททุกตัว ช่วยถามเจ้าของหน่อย", {"golf", "kokkok"}),
                         ("`@bots` in code is not a call", set())):
        _call(client, key, "workspace_post_message", {"bot": "dot", "room": "general", "text": text})
        assert set((_posts(db)[-1].metadata_ or {}).get("explicit_targets")) == called, text


def test_an_at_bots_reply_carries_the_wakes_depth_on(client, workspace, chatgpt, db, monkeypatch):
    """An @name starts a new request (depth 0); @bots goes on from the wake, so
    CLOUD_AGENT_MAX_DEPTH ends bots calling each other with it (Pixel Team #53)."""
    from unittest.mock import Mock

    from app.services import cloud_agent

    monkeypatch.setattr(cloud_agent._cloud_executor, "submit", Mock())
    _add_dot(client, workspace)
    _add_dot(client, workspace, "golf")
    key = _key(_setup(client, workspace))
    _subscribe(client, key)
    _room(db, workspace, bots=("dot", "golf"))

    async def answered(*_a):
        return True

    monkeypatch.setattr(grok, "_wait_for_wake", answered)
    asyncio.run(dots.invoke_dots_agent(db, workspace["id"], _trigger(db, workspace), _cfg(db), 2))
    ref = chatgpt.events[-1]["data"]["reference"]
    _call(client, key, "workspace_post_reply", {"reference": ref, "text": "@bots ตามต่อด้วย"})
    assert (_posts(db)[-1].metadata_ or {}).get("cloud_agent_depth") == 3

    asyncio.run(dots.invoke_dots_agent(db, workspace["id"], _trigger(db, workspace), _cfg(db), 2))
    ref = chatgpt.events[-1]["data"]["reference"]
    _call(client, key, "workspace_post_reply", {"reference": ref, "text": "@golf ช่วยดูหน่อย"})
    assert (_posts(db)[-1].metadata_ or {}).get("cloud_agent_depth") == 1


def test_a_retry_with_the_same_key_posts_once(client, workspace, db):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _room(db, workspace)
    args = {"room": "general", "text": "Done.", "key": "same"}
    _call(client, key, "workspace_post_message", args)
    again = _call(client, key, "workspace_post_message", args)
    assert again["isError"] is False and "not posted again" in again["content"][0]["text"]
    assert len(_posts(db)) == 1
    # No key: every call is a new message, and nobody is woken by it.
    _call(client, key, "workspace_post_message", {"room": "general", "text": "One."})
    _call(client, key, "workspace_post_message", {"room": "general", "text": "One."})
    posts = _posts(db)
    assert len(posts) == 3 and all((p.metadata_ or {}).get("explicit_targets") == [] for p in posts)


def test_a_dot_cannot_post_in_a_room_it_is_not_in(client, workspace, db):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _room(db, workspace, name="secret", title="Board", bots=())
    refused = _call(client, key, "workspace_post_message", {"room": "Board", "text": "hi"})
    assert refused["isError"] is True and "not in a room" in refused["content"][0]["text"]
    assert _posts(db, target="channel/secret") == []


def test_with_two_dots_the_post_names_which(client, workspace, db):
    _add_dot(client, workspace, "dot")
    _add_dot(client, workspace, "golf")
    key = _key(_setup(client, workspace))
    _room(db, workspace, bots=("dot", "golf"))
    unsure = _call(client, key, "workspace_post_message", {"room": "general", "text": "hi"})
    assert unsure["isError"] is True and "@dot" in unsure["content"][0]["text"]
    ok = _call(client, key, "workspace_post_message", {"bot": "@golf", "room": "general", "text": "hi"})
    assert ok["isError"] is False
    assert len(_posts(db, source="openagents:golf")) == 1
    other = _call(client, key, "workspace_post_message", {"bot": "someone", "room": "general", "text": "hi"})
    assert other["isError"] is True


# ── Working without a wake's reference (Pixel Team #44) ───────────────────────

def test_no_tool_needs_a_reference(client, workspace):
    _add_dot(client, workspace)
    tools = _mcp(client, _key(_setup(client, workspace)), "tools/list").json()["result"]["tools"]
    assert all("reference" not in (t["inputSchema"].get("required") or []) for t in tools)
    assert "bot" in next(t for t in tools if t["name"] == "workspace_read_room")["inputSchema"]["properties"]


def test_without_a_reference_a_dot_reads_its_room_and_answers_a_message(client, workspace, db, monkeypatch):
    from unittest.mock import Mock

    from app.services import cloud_agent

    monkeypatch.setattr(cloud_agent._cloud_executor, "submit", Mock())
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _room(db, workspace, bots=("dot",))
    event = _trigger(db, workspace, content="Who takes the marketing follow-up?")

    room = _call(client, key, "workspace_read_room", {"bot": "dot", "room": "general"})
    assert room["isError"] is False
    assert "marketing follow-up" in room["content"][0]["text"] and event["id"] in room["content"][0]["text"]
    assert _call(client, key, "workspace_search_knowledge", {"bot": "dot", "query": "marketing"})["isError"] is False

    thread = _call(client, key, "workspace_read_thread", {"bot": "dot", "message": event["id"]})
    text = thread["content"][0]["text"]
    assert thread["isError"] is False and "The message addressed to you" in text and f'message "{event["id"]}"' in text
    message_id = re.search(r"\(id ([^)]+)\)", room["content"][0]["text"]).group(1)
    posted = _call(client, key, "workspace_post_reply", {"bot": "dot", "message": message_id, "text": "I do."})
    assert posted["isError"] is False
    (reply,) = _posts(db)
    assert (reply.metadata_ or {}).get("in_reply_to") == event["id"]

    unplaced = _call(client, key, "workspace_post_reply", {"bot": "dot", "text": "where?"})
    assert unplaced["isError"] is True and "Name the room" in unplaced["content"][0]["text"]


def test_dot_pages_thread_and_room_list_with_ids(client, workspace, db, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.models import Channel, ChannelMember

    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _room(db, workspace, bots=("dot",))
    trigger = _trigger(db, workspace, content="Current question")
    start = datetime.now(timezone.utc)
    for i in range(12):
        room_name = f"extra-room-{i:02}"
        channel = Channel(id=str(uuid.uuid4()), workspace_id=workspace["id"], name=room_name,
                          title=room_name + " " + "r" * 150, created_at=start + timedelta(seconds=i))
        db.add(channel)
        db.flush()
        db.add(ChannelMember(channel_id=channel.id, agent_name="dot"))
        db.add(EventRecord(id=f"thread-row-{i}", network_id=workspace["id"], type="workspace.message.posted",
                           target=CHANNEL, source=HUMAN, timestamp=i + 10,
                           payload={"content": f"Prior message {i}: " + "x" * 200}))
    db.commit()
    monkeypatch.setattr(config, "BOT_READ_CHARS", 1600)

    def pages(tool, args):
        for _ in range(20):
            response = _call(client, key, tool, args)
            assert not response["isError"], response
            text = response["content"][0]["text"]
            yield text
            cursor = re.search(r"^Cursor: (\S+)$", text, re.M)
            if not cursor:
                return
            args["cursor"] = cursor.group(1)
        pytest.fail("paging did not terminate")

    history = list(pages("workspace_read_thread", {"bot": "dot", "message": trigger["id"]}))
    ids = re.findall(r"\(id ([^)]+)\)", "\n".join(history))
    assert len(history) > 1 and len(ids) == 13
    assert set(ids) == {trigger["id"], *(f"thread-row-{i}" for i in range(12))}
    rooms = list(pages("workspace_list_rooms", {"bot": "dot"}))
    listed = re.findall(r"\((extra-room-\d+)\)", "\n".join(rooms))
    assert len(rooms) > 1 and listed == [f"extra-room-{i:02}" for i in range(12)]


@pytest.fixture(params=("room", "direct"))
def thread_read(request, client, workspace, chatgpt, db, monkeypatch):
    from app.models import KnowledgeBody, KnowledgeEntry

    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _subscribe(client, key)
    direct = request.param == "direct"
    target = "openagents:dot" if direct else CHANNEL
    if not direct:
        _room(db, workspace)
    visibility = "direct" if direct else "channel"

    def add_message(event_id, timestamp, content, *, source=HUMAN, recipient=target):
        db.add(EventRecord(id=event_id, network_id=workspace["id"], type="workspace.message.posted",
                           source=source, target=recipient, visibility=visibility, timestamp=timestamp,
                           payload={"content": content, "message_type": "chat"}))

    add_message("read-older", 100, "Already know this")
    add_message("read-anchor", 200, "Last message the bot knows")
    add_message("read-newer", 200, "New message", source="openagents:dot", recipient=HUMAN if direct else target)
    entry_id = str(uuid.uuid4())
    updated = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    db.add(KnowledgeEntry(id=entry_id, workspace_id=workspace["id"], slug="release-checklist",
                          title="Release checklist", created_by=HUMAN, visibility="public", updated_at=updated))
    db.flush()
    db.add(KnowledgeBody(entry_id=entry_id, content="Confirm the staging receipt."))
    db.commit()

    uploaded = client.post("/v1/files", headers=_headers(workspace), data={"network": workspace["id"]},
                           files={"file": ("details.txt", b"Details for this question", "text/plain")})
    assert uploaded.status_code == 200, uploaded.text
    file_id = uploaded.json()["data"]["id"]
    trigger = _trigger(db, workspace, target=target, content="Check @knowledge:release-checklist")
    row = db.get(EventRecord, trigger["id"])
    row.payload = {**row.payload, "attachments": [{"fileId": file_id, "filename": "details.txt"}]}
    db.commit()
    trigger["payload"] = row.payload
    cfg = _cfg(db)

    async def answered(*args):
        return True

    monkeypatch.setattr(grok, "_wait_for_wake", answered)
    asyncio.run(dots.invoke_dots_agent(db, workspace["id"], trigger, cfg, 0))
    reference = chatgpt.events[-1]["data"]["reference"]

    def call(**args):
        return _call(client, key, "workspace_read_thread", {"reference": reference, **args})

    def read(**args):
        result = call(**args)
        assert result["isError"] is False, result
        return result["content"][0]["text"]

    return SimpleNamespace(call=call, read=read, add_message=add_message, target=target,
                           trigger=trigger["id"], file_id=file_id,
                           wake_fields={"a": cfg.id, "e": trigger["id"]})


def _assert_files_note_follows_trigger(text, message_id, file_id):
    """Check the separate note and its file entry after the addressed row."""
    trigger = text.index(f"(id {message_id})")
    heading = text.index(f"\n\n{THREAD_FILES_HEADING}")
    entry = text.index(f"\n- details.txt (text/plain, 25 bytes), file_id: {file_id}\n")
    assert trigger < heading < entry


@pytest.mark.parametrize("thread_read", ["room"], indirect=True)
def test_read_thread_without_until_id_keeps_full_page(thread_read):
    text = thread_read.read()
    assert re.findall(r"\(id ([^)]+)\)", text) == ["read-older", "read-anchor", "read-newer", thread_read.trigger]
    assert "## Release checklist (@knowledge:release-checklist, named in the message)\nConfirm the staging receipt." in text
    assert (text.index("Already know this") < text.index("The message addressed to you:")
            < text.index(f"file_id: {thread_read.file_id}"))


@pytest.mark.parametrize("thread_read", ["direct"], indirect=True)
def test_read_thread_with_until_id_keeps_new_messages_and_titles(thread_read):
    text = thread_read.read(until_id="read-anchor")
    assert re.findall(r"\(id ([^)]+)\)", text) == ["read-newer", thread_read.trigger]
    assert (text.index("New message") < text.index("The message addressed to you:")
            < text.index(f"file_id: {thread_read.file_id}"))
    assert "Release checklist" in text and "2026-01-02T03:04:05" in text
    assert "Confirm the staging receipt." not in text
    assert grok._was_read(thread_read.wake_fields)


@pytest.mark.parametrize("thread_read", ["room"], indirect=True)
@pytest.mark.parametrize(
    "until_id", [None, "read-anchor", "x" * 29_996 + "\nend"], ids=["full", "newer", "fallback"],
)
def test_read_thread_pages_the_original_snapshot_without_repeating_the_addressed_message(
    thread_read, db, until_id, monkeypatch,
):
    """End-to-end smoke test for the signed thread tool's paging modes."""
    from app.boundary import bot_tool_dispatch

    clock = SimpleNamespace(time=lambda: 10)
    monkeypatch.setattr(bot_tool_dispatch, "time", clock)
    page_ids = [f"read-page-{i}" for i in range(8)]
    for i, event_id in enumerate(page_ids):
        thread_read.add_message(event_id, 300 + i, f"Message {i}: " + "x" * 3500)
    db.commit()

    newer_only = until_id == "read-anchor"
    args = {"until_id": until_id} if until_id is not None else {}
    assert not grok._was_read(thread_read.wake_fields)
    first = thread_read.read(**args)
    assert grok._was_read(thread_read.wake_fields)
    if newer_only:
        assert "- Release checklist · last updated 2026-01-02T03:04:05" in first
        assert "Confirm the staging receipt." not in first
    if until_id is not None and not newer_only:
        assert first.splitlines()[0] == UNKNOWN_UNTIL_NOTICE
        assert first.count(UNKNOWN_UNTIL_NOTICE) == 1
    assert re.findall(r"\(id ([^)]+)\)", first)[-1] == thread_read.trigger
    _assert_files_note_follows_trigger(first, thread_read.trigger, thread_read.file_id)
    cursor = re.search(r"^Cursor: (\S+)$", first, re.M)
    assert cursor, first[:500]
    args["cursor"] = cursor.group(1)
    assert thread_read.call(cursor=args["cursor"], until_id="read-newer")["isError"] is True
    thread_read.add_message("read-after-snapshot", 11_000, "Outside the snapshot")
    db.commit()
    clock.time = lambda: 12

    pages = [first]
    for _ in range(4):
        text = thread_read.read(**args)
        assert "The message addressed to you:" not in text
        assert THREAD_FILES_HEADING not in text
        assert f"file_id: {thread_read.file_id}" not in text
        assert UNKNOWN_UNTIL_NOTICE not in text
        pages.append(text)
        cursor = re.search(r"^Cursor: (\S+)$", text, re.M)
        if not cursor:
            break
        args["cursor"] = cursor.group(1)
    else:
        pytest.fail("thread history did not reach the end")
    assert all(len(text) <= config.BOT_READ_CHARS for text in pages)
    ids = re.findall(r"\(id ([^)]+)\)", "\n".join(pages))
    expected = [thread_read.trigger, "read-newer", *page_ids]
    if not newer_only:
        expected.extend(("read-older", "read-anchor"))
    assert sorted(ids) == sorted(expected)
    assert "No more older messages." in pages[-1]


@pytest.mark.parametrize("thread_read", ["room"], indirect=True)
def test_read_thread_refuses_a_cursor_after_the_anchor_is_recalled(sign_in, thread_read, client, workspace, db, monkeypatch):
    """End-to-end smoke test for the tool error after a sender recalls its cutoff."""
    sender = sign_in(workspace, "thread-reader")
    anchor = db.get(EventRecord, "read-anchor")
    anchor.source = "human:thread-reader@issue.test"
    anchor.metadata_ = {"target_agents": ["__no_response__"]}
    for index in range(5):
        thread_read.add_message(f"read-page-{index}", 300 + index, "x" * 400)
    db.commit()

    with monkeypatch.context() as paging:
        paging.setattr(config, "BOT_READ_CHARS", 1600)
        first = thread_read.read(until_id="read-anchor")
        cursor = re.search(r"^Cursor: (\S+)$", first, re.M)
        assert cursor and "Already know this" not in first

        recalled = client.post(f"/v1/events/read-anchor/recall?network={workspace['id']}", headers=sender)
        assert recalled.status_code == 200, recalled.text
        result = thread_read.call(until_id="read-anchor", cursor=cursor.group(1))
        assert result["isError"] is True
        assert result["content"][0]["text"] == "This item has changed. Start the read again without a cursor."

    full_page = thread_read.read()
    assert "Already know this" in full_page and "read-anchor" not in full_page
    assert thread_read.read(until_id="read-anchor") == f"{UNKNOWN_UNTIL_NOTICE}\n{full_page}"


def test_read_thread_with_an_id_from_another_thread_returns_full_page(thread_read, workspace, db):
    """End-to-end smoke test that a signed thread read cannot use a foreign cutoff."""
    if thread_read.target == CHANNEL:
        _room(db, workspace, name="other-room")
        thread_read.add_message("read-foreign", 200, "Elsewhere", recipient="channel/other-room")
    else:
        thread_read.add_message("read-foreign", 200, "Elsewhere", source="human:other@example.test")
    db.commit()

    text = thread_read.read(until_id="read-foreign")
    assert text.splitlines()[0] == UNKNOWN_UNTIL_NOTICE
    assert re.findall(r"\(id ([^)]+)\)", text) == ["read-older", "read-anchor", "read-newer", thread_read.trigger]
    assert "## Release checklist (@knowledge:release-checklist, named in the message)\nConfirm the staging receipt." in text
    assert text.index("New message") < text.index("The message addressed to you:")
    _assert_files_note_follows_trigger(text, thread_read.trigger, thread_read.file_id)


def test_dot_gets_a_bad_request_tool_error_for_nul_in_knowledge(client, workspace):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    result = _call(client, key, "workspace_create_knowledge", {"bot": "dot", "title": "NUL", "content": "a\x00b"})
    assert result["isError"] is True and result["_meta"]["status"] == 400
    assert "U+0000" in result["content"][0]["text"]


def test_without_a_reference_a_dot_stays_in_its_own_rooms(client, workspace, db):
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    _room(db, workspace, name="secret", title="Board", bots=())
    event = _trigger(db, workspace, target="channel/secret")
    for tool, args in (("workspace_read_thread", {"message": event["id"]}),
                       ("workspace_read_room", {"room": "Board"}),
                       ("workspace_post_reply", {"room": "Board", "text": "hi"})):
        refused = _call(client, key, tool, args)
        assert refused["isError"] is True, tool
    stale = _call(client, key, "workspace_read_room", {"reference": "forged", "room": "Board"})
    assert stale["isError"] is True and "Call again without it" in stale["content"][0]["text"]
    assert _posts(db, target="channel/secret") == []


def test_a_dot_has_the_file_tool_and_it_holds_to_the_reference(client, workspace):
    """Pixel Team #30: dots open a waking message's photos with workspace_read_file."""
    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    got = _call(client, key, "workspace_read_file", {"reference": "forged", "file_id": "x"})
    assert got["isError"] is True and "Unknown tool" not in str(got)


def test_issue_tools_use_a_dots_wake_and_save_a_comment_on_the_issue(client, workspace, db):
    from app.models import Channel, Issue, IssueComment, IssueThread

    _add_dot(client, workspace)
    key = _key(_setup(client, workspace))
    if db.scalar(select(Channel).where(Channel.workspace_id == workspace["id"], Channel.name == "general")) is None:
        db.add(Channel(workspace_id=workspace["id"], name="general", visibility="public"))
    db.add(Channel(workspace_id=workspace["id"], name="owner-only", visibility="private"))
    db.commit()
    reference = dots._sign("dots-wake", {"a": _cfg(db).id, "c": CHANNEL, "s": HUMAN, "t": int(time.time())})
    made = _call(client, key, "workspace_create_issue", {
        "reference": reference, "title": "Check counts", "room": "owner-only", "channel_name": "owner-only",
    })
    assert made["isError"] is False
    assert _call(client, key, "workspace_comment_issue",
                 {"reference": reference, "number": 1, "text": "One left."})["isError"] is False
    parsed = _call(client, key, "workspace_read_issue", {"reference": reference, "number": 1})
    assert parsed["isError"] is False and "One left." in parsed["content"][0]["text"]
    assert _call(client, key, "workspace_read_issue", {"reference": "invalid", "number": 1})["isError"] is True
    issue = db.scalar(select(Issue).where(Issue.workspace_id == workspace["id"]))
    note = db.scalar(select(IssueComment).where(IssueComment.issue_id == issue.id))
    assert (issue.status, note.author, note.content) == ("open", "openagents:dot", "One left.")
    assert db.scalars(select(Channel.name).join(IssueThread).where(IssueThread.issue_id == issue.id)).all() == ["general"]
