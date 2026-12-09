"""Yumi's tool layer (services/yumi.py) against a fake Workspace API that answers as the routes do."""

import asyncio

import pytest

from app.services.yumi import execute_tool, workspace_state_summary

PERSON = "test@example.com"


class FakeApi:
    def __init__(self):
        self.workspace_id, self.acting_email = "ws-1", PERSON
        self.posts = []

    async def get(self, path, **params):
        if path == "/v1/discover":
            return {"ok": True, "data": {"agents": [
                {"address": "openagents:yumi", "builtin": True, "status": "online"},
                {"address": "openagents:agent-alpha", "status": "online"},
            ], "channels": []}}
        if path == "/v1/nodes":
            return {"ok": True, "data": []}
        raise AssertionError(path)

    async def post(self, path, json=None):
        self.posts.append((path, json))
        return {"ok": True, "data": {}}


def test_the_summary_names_the_agents_and_the_nodes():
    summary = asyncio.run(workspace_state_summary(FakeApi()))
    assert "agent-alpha" in summary
    assert "nodes" in summary.lower()


@pytest.mark.parametrize("allow_delegation", [True, False])
def test_a_hand_off_is_made_only_for_a_persons_trigger_as_the_person_sent_via_yumi(allow_delegation):
    api = FakeApi()
    res = asyncio.run(execute_tool(api, "yumi", "post_to_thread",
                                   {"thread": "research", "message": "@agent-alpha please review the plan"},
                                   channel_name="plan", allow_delegation=allow_delegation))
    if not allow_delegation:
        assert res["ok"] is False and api.posts == []
        return
    assert res["ok"] and res["delivered_to"] == ["agent-alpha"], res
    (path, event), = api.posts
    assert path == "/v1/events" and event["target"] == "channel/research"
    assert event["source"] == f"human:{PERSON}"
    assert event["metadata"]["sent_via"] == "yumi"
