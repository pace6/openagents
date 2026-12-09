"""Signed bot tool wire calls with memory driving ports."""

import re
from contextlib import nullcontext

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.boundary import bot_rooms, bot_tool_dispatch
from app.business.bot_room_reads import ActivityItem
from app.business.bot_tools import BotRoomName, BotToolActor
from app.business.conversations import Message
from app.config import config
from app.database import get_db
from app.routers import bot_mcp, bot_tools
from app.services import bot_issues


BOT = BotToolActor("bot-1", "workspace-1", "nok", "owner@bot-tools.test")
SENDER = "human:mia@bot-tools.test"
ROOM = BotRoomName("sales", "Sales")
LUNCH = BotRoomName("lunch", "Lunch")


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
    scope = lambda *_: nullcontext()
    monkeypatch.setattr(bot_tool_dispatch, "_tool_access", queries, raising=False)
    monkeypatch.setattr(bot_tool_dispatch, "_tool_scope", scope, raising=False)
    monkeypatch.setattr(bot_rooms, "_binding", (queries, scope), raising=False)
    app = FastAPI()
    app.include_router(bot_tools.router)
    app.include_router(bot_mcp.router)
    app.dependency_overrides[get_db] = lambda: None
    client = TestClient(app)
    token = bot_issues.run_reference(BOT, "channel/sales", SENDER, "wake", depth=2)
    return client, token, queries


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
