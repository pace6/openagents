"""Signed bot tool wire calls with memory driving ports."""

import re
import time
from contextlib import nullcontext
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.boundary import bot_post_tools, bot_rooms, bot_tool_dispatch, conversations
from app.business.bot_posts import BotAnswerTarget, BotFreeContext, BotPostReceipt
from app.business.bot_room_reads import ActivityItem
from app.business.bot_tools import BotRoomName, BotToolActor
from app.business.conversations import BotThread, DirectHistory, Message, Page, SnapshotHistory, ThreadHistory
from app.config import config
from app.database import get_db
from app.routers import bot_mcp, bot_tools, dots, grokbot
from app.services import bot_issues, dots_agent, grokbot_agent, thread_collaboration


BOT = BotToolActor("bot-1", "workspace-1", "nok", "owner@bot-tools.test")
SENDER = "human:mia@bot-tools.test"
from tests.unit.shared_facts import room_value

ROOM = BotRoomName("sales", "Sales")
LUNCH = BotRoomName("lunch", "Lunch")


def no_scope(*_args, **_kwargs):
    return nullcontext()


def message(key, *, room=ROOM, sender=None, text=None):
    metadata = {"sender_display_name": sender} if sender else {"sender_email": SENDER.removeprefix("human:")}
    return Message(key, BOT.workspace_id, "workspace.message.posted", SENDER, f"channel/{room.name}", 123,
                   {"content": text or key, **metadata}, {}, "channel")


class RoomPages:
    def __init__(self):
        self.rooms = {"sales": ROOM, "lunch": LUNCH}
        self.history = [
            message("newest", sender="Mia [Reader]", text="first line\n" + "x" * 350 + "\nlast line"),
            message("older", text="The earlier message."),
        ]
        self.hits = {
            ("nightly", "report"): [message("new-report", text="Nightly report " + "x" * 140),
                                    message("old-report", text="Older nightly report " + "y" * 140)],
        }

    def resolve_run_bot(self, configuration_id):
        return BOT if configuration_id == BOT.id else None

    def read(self, bot, asker, name, present):
        if name in self.rooms:
            return present(self.rooms[name], lambda offset, size: self.history[offset:offset + size])
        return tuple(self.rooms.values())

    def activity(self, bot, asker, hours, present):
        if asker == "human:guest@outside.test":
            return None
        rooms = (ActivityItem(LUNCH, 1, (message("lunch-today", room=LUNCH, text="x" * 120),)),
                 ActivityItem(ROOM, 1, (message("sales-today", text="y" * 120),)))
        return present(lambda _snapshot, offset: iter(rooms[offset:]))

    def search(self, bot, asker, words, present):
        messages = self.hits.get(words, ())
        return present(self.rooms, lambda offset, count: messages[offset:offset + count])

@pytest.fixture
def signed_tools(monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "bot-tool-boundary-tests")
    queries = RoomPages()
    monkeypatch.setattr(bot_tool_dispatch, "_tool_access", queries, raising=False)
    monkeypatch.setattr(bot_tool_dispatch, "_tool_scope", no_scope, raising=False)
    monkeypatch.setattr(bot_rooms, "_binding", (queries, no_scope), raising=False)
    app = FastAPI()
    app.include_router(bot_tools.router)
    app.include_router(bot_mcp.router)
    app.include_router(dots.router)
    app.include_router(grokbot.router)
    app.dependency_overrides[get_db] = lambda: None
    client = TestClient(app)
    token = bot_issues.run_reference(BOT, "channel/sales", SENDER, "wake", depth=2)
    return client, token, queries


class MemoryPosts:
    def __init__(self):
        self.sent = []
        self.rooms = ()
        self.contexts = {}
        self.replies = {}

    def list_rooms(self, bot):
        return self.rooms

    async def post(self, bot, room, text, files, key, message_id, *, person="", depth=0):
        self.sent.append(bot)
        return BotPostReceipt("Posted in #general.")

    def free_context(self, bot, room, message, *, needs_room, person=""):
        return self.contexts[bot, room, message, needs_room]

    async def reply(self, bot, target, text, files):
        return self.replies[bot, target, text]


@pytest.fixture
def dot_tools(signed_tools, monkeypatch):
    client, _, _ = signed_tools
    dot = replace(BOT, id="dot-id", agent_name="dot")
    owned = [dot]

    def agents(_db, link, provider):
        if provider == dots_agent.DOTS_PROVIDER and (link.workspace_id, link.owner) == (dot.workspace_id, dot.owner_email):
            return owned
        return []

    posts = MemoryPosts()
    monkeypatch.setattr(grokbot_agent, "agents_of", agents)
    monkeypatch.setattr(grokbot_agent, "touch_contact", lambda *_: None)
    monkeypatch.setattr(bot_post_tools, "_binding", (posts, no_scope), raising=False)
    key = dots_agent.connection_key(dot.workspace_id, dot.owner_email)

    def call(tool, args):
        response = client.post(f"/v1/mcp/dots/{key}", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": tool, "arguments": args}})
        assert response.status_code == 200
        return response.json()["result"]

    return call, owned, posts


@pytest.fixture
def grok_tools(signed_tools, monkeypatch):
    client, _, _ = signed_tools
    bot = replace(BOT, id="grok-id", agent_name="grok")

    def agents(_db, link, provider=grokbot_agent.GROKBOT_PROVIDER):
        if provider == grokbot_agent.GROKBOT_PROVIDER and (link.workspace_id, link.owner) == (bot.workspace_id, bot.owner_email):
            return [bot]
        return []

    posts = MemoryPosts()
    monkeypatch.setattr(grokbot_agent, "agents_of", agents)
    monkeypatch.setattr(grokbot_agent, "touch_contact", lambda *_: None)
    monkeypatch.setattr(bot_post_tools, "_binding", (posts, no_scope), raising=False)
    key = grokbot_agent.connection_key(bot.workspace_id, bot.owner_email)

    def call(tool, args):
        response = client.post("/v1/mcp/grok", headers={grokbot_agent.KEY_HEADER: key}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args},
        })
        assert response.status_code == 200
        return response.json()["result"]

    return call, bot, posts


def signed_call(client, token, name, args):
    response = client.post("/v1/bot-tools", json={"reference": token, "tool": name, "args": args})
    assert response.status_code == 200
    return response.json()["data"]


def cursor(text):
    return re.search(r"^Cursor: (\S+)$", text, re.M)[1]


def test_signed_room_returns_whole_messages_and_the_next_page(signed_tools, monkeypatch):
    client, token, queries = signed_tools
    monkeypatch.setattr(config, "BOT_READ_CHARS", 240)
    args = {"room": "#Sales"}
    first = signed_call(client, token, "workspace_read_room", args)
    assert first["ok"] is True
    assert queries.history[0].payload["content"] in first["text"]
    assert "[Mia Reader] (id newest)" in first["text"]
    assert SENDER.removeprefix("human:") not in first["text"]
    assert "(id older)" not in first["text"]
    args["cursor"] = cursor(first["text"])
    second = signed_call(client, token, "workspace_read_room", args)
    assert second["ok"] is True
    assert "[mia] (id older) The earlier message." in second["text"]
    assert SENDER.removeprefix("human:") not in second["text"]
    assert "(id newest)" not in second["text"] and "No more older messages." in second["text"]


def test_signed_activity_and_search_render_room_names_with_distinct_message_pages(signed_tools, monkeypatch):
    client, token, _ = signed_tools
    monkeypatch.setattr(config, "BOT_READ_CHARS", 330)
    for tool, args, first_id, second_id, first_heading, second_heading in (
        ("workspace_room_activity", {}, "lunch-today", "sales-today", "#Lunch", "#Sales"),
        ("workspace_search_rooms", {"query": "nightly report"}, "new-report", "old-report", "#Sales", "#Sales"),
    ):
        first = signed_call(client, token, tool, args)
        second = signed_call(client, token, tool, {**args, "cursor": cursor(first["text"])})
        assert first["ok"] and second["ok"]
        assert (first_heading in first["text"]) and (second_heading in second["text"])
        assert re.findall(r"\(id ([^)]+)\)", first["text"]) == [first_id]
        assert re.findall(r"\(id ([^)]+)\)", second["text"]) == [second_id]
        assert "Cursor:" not in second["text"]

    guest = bot_issues.run_reference(BOT, "channel/sales", "human:guest@outside.test")
    assert signed_call(client, guest, "workspace_room_activity", {}) == {
        "ok": True, "text": "You are in no room the person asking may see.",
    }


def test_signed_run_reports_a_missing_bot_without_entering_its_tool(signed_tools):
    client, _, _ = signed_tools
    bot = BotToolActor("removed-config", BOT.workspace_id, BOT.agent_name, BOT.owner_email)
    token = bot_issues.run_reference(bot, "channel/sales", SENDER)
    refused = signed_call(client, token, "workspace_read_room", {"room": "sales"})
    assert refused == {"ok": False, "text": "This bot is no longer in the team."}


def test_signed_http_refuses_forged_and_expired_references(signed_tools, monkeypatch):
    client, token, _ = signed_tools
    def call(reference):
        return signed_call(client, reference, "workspace_read_room", {"room": "sales"})

    assert call(token)["ok"] is True
    refusal = {"ok": False, "text": "This reference has expired or the tool is unknown. Ask again in the thread."}
    body, signature = token.split(".")
    corrupted = ("x" if signature[0] != "x" else "y") + signature[1:]
    assert call(f"{body}.{corrupted}") == refusal

    now = time.time()
    monkeypatch.setattr(grokbot_agent.time, "time", lambda: now + bot_issues.RUN_AGE + 60)
    assert call(token) == refusal


def test_dot_free_post_uses_the_named_owned_bot(dot_tools):
    call, owned, posts = dot_tools
    dot = owned[0]
    owned.append(golf := replace(dot, id="golf-id", agent_name="golf"))
    args = {"room": "general", "text": "hi"}

    unsure = call("workspace_post_message", args)
    assert unsure["isError"] is True and "@dot" in unsure["content"][0]["text"]
    assert call("workspace_post_message", {**args, "bot": "@golf"})["isError"] is False
    assert call("workspace_post_message", {**args, "bot": "someone"})["isError"] is True
    assert posts.sent == [golf]


def test_dot_refuses_unavailable_free_context_and_does_not_fall_back_from_a_bad_reference(dot_tools):
    call, owned, posts = dot_tools
    dot = owned[0]
    refusal = BotPostReceipt("No message with that id in a room you are in.", True)
    posts.contexts[dot, "", "private", True] = refusal
    result = call("workspace_read_thread", {"message": "private"})
    assert result == {"isError": True, "content": [{"type": "text", "text": refusal.text}]}

    refusal = BotPostReceipt("You are not in a room called Board. Your rooms: none.", True)
    posts.contexts[dot, "Board", "", True] = refusal
    posts.contexts[dot, "Board", "", False] = refusal
    result = call("workspace_post_reply", {"room": "Board", "text": "hi"})
    assert result == {"isError": True, "content": [{"type": "text", "text": refusal.text}]}
    read = call("workspace_read_room", {"room": "Board"})
    assert read == result

    stale = call("workspace_read_room", {"reference": "forged", "room": "Board"})
    assert stale["isError"] is True and "Call again without it" in stale["content"][0]["text"]


def test_dot_room_list_pages_each_id_once(dot_tools, monkeypatch):
    call, _, posts = dot_tools
    room_names = [f"extra-room-{index:02}" for index in range(12)]
    posts.rooms = tuple(room_value(name, title=name + " " + "r" * 150) for name in room_names)
    monkeypatch.setattr(config, "BOT_READ_CHARS", 1600)

    first = call("workspace_list_rooms", {"bot": "dot"})
    assert first["isError"] is False
    first_text = first["content"][0]["text"]
    second = call("workspace_list_rooms", {"bot": "dot", "cursor": cursor(first_text)})
    assert second["isError"] is False
    second_text = second["content"][0]["text"]
    assert re.findall(r"\((extra-room-\d+)\)", first_text + "\n" + second_text) == room_names
    assert "Cursor:" not in second_text


def test_dot_thread_read_translates_the_direct_history_page(dot_tools, monkeypatch):
    call, owned, _ = dot_tools
    addressed_id = "private-question"
    request = DirectHistory(SENDER, "openagents:dot", SnapshotHistory(500, 0, 0, addressed_id))
    row = Message("from-read-port", BOT.workspace_id, "workspace.message.posted", SENDER, "openagents:dot",
                  123, {"content": "Context from the driving port"}, {}, "direct")
    received = []

    class DirectHistoryReads:
        def plan_bot_thread(self, target, source, snapshot, event, reaction, until_id, since=0):
            assert (target, source, event) == (request.recipient, request.sender, addressed_id)
            return BotThread(None, ThreadHistory(request, None, False))

        def read_dm(self, request):
            received.append(request)
            return Page([row])

        def read_room(self, request):
            return Page([])

    monkeypatch.setattr(conversations, "_binding", (DirectHistoryReads(), no_scope), raising=False)
    monkeypatch.setattr(thread_collaboration, "instructions_for", lambda *_: None)
    reference = dots_agent._sign("dots-wake", {"a": owned[0].id, "c": "openagents:dot", "s": SENDER,
                                               "e": addressed_id, "t": time.time()})

    result = call("workspace_read_thread", {"reference": reference})
    assert result["isError"] is False
    assert "Context from the driving port" in result["content"][0]["text"]
    (page,) = received
    assert isinstance(page, DirectHistory)
    assert (page.sender, page.recipient, page.window.exclude_message) == (SENDER, "openagents:dot", addressed_id)


def test_grok_signed_reply_preserves_the_post_refusal(grok_tools):
    call, grok, posts = grok_tools
    target = BotAnswerTarget("openagents:grok", "core", "wake", 0)
    text = "A reply."
    refusal = "target must be a room (channel/…), a person (human:…) or a bot (openagents:…)"
    posts.replies[grok, target, text] = BotPostReceipt(refusal, True)
    reference = grokbot_agent._sign("grokbot-wake", {"a": grok.id, "c": target.address, "s": target.asker,
                                                   "e": target.message_id, "t": time.time()})

    result = call("workspace_post_reply", {"reference": reference, "text": text})
    assert result == {"isError": True, "content": [{"type": "text", "text": refusal}]}


def test_grok_free_tools_list_rooms_and_report_an_empty_reply(grok_tools):
    call, grok, posts = grok_tools
    posts.rooms = (room_value("parity", title="Parity", id="room"),)
    posts.contexts[grok, "parity", "", True] = BotFreeContext("channel/parity", "openagents:grok")
    refusal = "Nothing to post: text is empty."
    target = BotAnswerTarget("channel/parity", "openagents:grok", None, 0)
    posts.replies[grok, target, ""] = BotPostReceipt(refusal, True)
    posts.replies[grok, target, "   "] = BotPostReceipt("Posted in the thread.")

    rooms = call("workspace_list_rooms", {})
    assert rooms["isError"] is False and "#Parity (parity)" in rooms["content"][0]["text"]
    reply = call("workspace_post_reply", {"room": "parity", "text": "   "})
    assert reply == {"isError": True, "content": [{"type": "text", "text": refusal}]}


def test_hosted_call_needs_a_live_run_token(signed_tools):
    client, token, _ = signed_tools

    def invoke(name, bearer=None):
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        response = client.post("/v1/mcp/bot", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": {"room": "sales"}}})
        assert response.status_code == 200
        return response.json()

    for refused in (None, token + "forged"):
        result = invoke("workspace_read_room", refused)["result"]
        assert result["isError"] is True
        assert "This run's token has expired or is not one" in result["content"][0]["text"]
    result = invoke("workspace_read_room", token)["result"]
    assert result["isError"] is False and "(id newest)" in result["content"][0]["text"]
    assert invoke("workspace_ack", token)["error"]["code"] == -32602
