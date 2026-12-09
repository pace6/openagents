"""Yumi's tool layer (services/yumi.py) against a fake Workspace API that answers as the routes do."""

import asyncio

import pytest

from app.services.yumi import execute_tool, workspace_state_summary

PERSON = "test@example.com"


def _chat(source, content, **payload):
    return {"source": source, "payload": {"content": content, "message_type": "chat", **payload}}


class FakeApi:
    def __init__(self, events=(), channels=()):
        self.workspace_id, self.acting_email = "ws-1", PERSON
        self.events, self.channels = list(events), list(channels)
        self.gets, self.posts = [], []

    async def get(self, path, **params):
        self.gets.append((path, params))
        if path == "/v1/discover":
            return {"ok": True, "data": {"agents": [
                {"address": "openagents:yumi", "builtin": True, "status": "online"},
                {"address": "openagents:agent-alpha", "status": "online"},
            ], "channels": self.channels}}
        if path == "/v1/nodes":
            return {"ok": True, "data": []}
        if path == "/v1/events":
            return {"ok": True, "data": {"events": self.events}}
        raise AssertionError(path)

    async def post(self, path, json=None):
        self.posts.append((path, json))
        return {"ok": True, "data": {}}


def run(api, tool, args, **kw):
    return asyncio.run(execute_tool(api, "yumi", tool, args, **kw))


def test_the_summary_names_the_agents_and_the_nodes():
    summary = asyncio.run(workspace_state_summary(FakeApi()))
    assert "agent-alpha" in summary
    assert "nodes" in summary.lower()


@pytest.mark.parametrize("allow_delegation", [True, False])
def test_a_hand_off_is_made_only_for_a_persons_trigger_as_the_person_sent_via_yumi(allow_delegation):
    api = FakeApi()
    res = run(api, "post_to_thread", {"thread": "research", "message": "@agent-alpha please review the plan"},
              channel_name="plan", allow_delegation=allow_delegation)
    if not allow_delegation:
        assert res["ok"] is False and api.posts == []
        return
    assert res["ok"] and res["delivered_to"] == ["agent-alpha"], res
    (path, event), = api.posts
    assert path == "/v1/events" and event["target"] == "channel/research"
    assert event["source"] == f"human:{PERSON}"
    assert event["metadata"]["sent_via"] == "yumi"


def test_adding_an_unknown_agent_is_refused_before_any_route_is_called():
    api = FakeApi()
    res = run(api, "add_agent_to_thread", {"agent_name": "nobody-here"}, channel_name="plan")
    assert res["ok"] is False and api.posts == []


@pytest.mark.parametrize("args, expected", [
    ({"thread": "channel/research", "limit": 2}, [("Mia", "second"), ("agent-alpha", "third")]),
    ({"thread": "research"}, [("agent-alpha", "first"), ("Mia", "second"), ("agent-alpha", "third")]),
])
def test_reading_a_thread_gives_its_chat_oldest_first_with_speakers_up_to_the_limit(args, expected):
    # The route answers newest first.
    api = FakeApi(events=[
        _chat("openagents:agent-alpha", "third"),
        {"source": "openagents:agent-alpha", "payload": {"content": "working", "message_type": "status"}},
        _chat(f"human:{PERSON}", "second", sender_display_name="Mia"),
        _chat(f"human:{PERSON}", "   "),
        _chat("openagents:agent-alpha", "first"),
    ])
    res = run(api, "read_thread", args)
    assert res["ok"] and res["thread_id"] == "research"
    assert [(line["speaker"], line["text"]) for line in res["messages"]] == expected
    (path, params), = api.gets
    assert path == "/v1/events" and params["channel"] == "research" and params["sort"] == "desc"


def test_listing_threads_leaves_out_routine_and_deleted_rooms():
    api = FakeApi(channels=[
        {"address": "channel/plan", "title": "Plan", "participants": ["agent-alpha", "__no_response__"]},
        {"address": "channel/routines:agent-alpha", "title": "Routines"},
        {"address": "channel/old", "title": "Old", "status": "deleted"},
    ])
    res = run(api, "list_threads", {})
    assert res["ok"]
    assert [(t["thread_id"], t["agents"]) for t in res["threads"]] == [("plan", ["agent-alpha"])]
