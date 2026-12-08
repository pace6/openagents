"""Yumi formats Watch tool results at its Workspace API boundary."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.yumi import bridged_thread_context, execute_tool, thread_context


@pytest.mark.asyncio
async def test_yumi_arms_a_thread_and_an_agent_watch():
    workspace = "workspace"
    post = AsyncMock(side_effect=[
        {"ok": True, "data": {"watch": {"id": "thread-watch"}}},
        {"ok": True, "data": {"watch": {"id": "agent-watch"}}},
    ])
    api = SimpleNamespace(workspace_id=workspace, post=post)
    thread = await execute_tool(api, "yumi", "watch_thread",
                                {"thread": "work", "note": "relay to Li Lei", "minutes": 45}, channel_name="origin")
    assert thread["ok"] and thread["watching"] == "thread work" and "Armed" in thread["note"]
    assert thread["watch_id"] == "thread-watch"
    post.assert_awaited_with("/v1/watches", json={
        "network": workspace, "source": "openagents:yumi", "channel": "origin", "subject_kind": "thread",
        "subject": "work", "note": "relay to Li Lei", "minutes": 45,
    })
    agent = await execute_tool(api, "yumi", "watch_agent",
                               {"agent": "agent-alpha", "note": "any result"}, channel_name="origin")
    assert agent["ok"]
    post.assert_awaited_with("/v1/watches", json={
        "network": workspace, "source": "openagents:yumi", "channel": "origin", "subject_kind": "agent",
        "subject": "agent-alpha", "note": "any result",
    })


@pytest.mark.asyncio
@pytest.mark.parametrize(("thread", "origin"), [("origin", "origin"), ("work", None)], ids=["current", "outside"])
async def test_yumi_refuses_the_current_thread_and_a_watch_outside_any_thread(thread, origin):
    api = SimpleNamespace(workspace_id="workspace", post=AsyncMock())
    result = await execute_tool(api, "yumi", "watch_thread", {"thread": thread, "note": "x"}, channel_name=origin)
    assert result["ok"] is False
    api.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_yumi_lists_subjects_and_confirms_a_stopped_watch():
    thread = {"id": "thread-watch", "subject": "work"}
    agent = {"id": "agent-watch", "subject": "agent-alpha"}
    api = SimpleNamespace(
        workspace_id="workspace",
        get=AsyncMock(side_effect=[
            {"ok": True, "data": {"watches": [thread, agent]}},
            {"ok": True, "data": {"watches": [agent]}},
        ]),
        request=AsyncMock(return_value={"ok": True, "data": {"id": "thread-watch", "status": "stopped"}}),
    )

    result = await execute_tool(api, "yumi", "list_watches", {})
    assert {row["subject"] for row in result["watches"]} == {"work", "agent-alpha"}
    api.get.assert_awaited_with("/v1/watches", network="workspace", source="openagents:yumi")

    stopped = await execute_tool(api, "yumi", "stop_watch", {"watch_id": "thread-watch"})
    assert stopped["ok"] and stopped["status"] == "stopped"
    api.request.assert_awaited_once_with("DELETE", "/v1/watches/thread-watch", params={"network": "workspace"})
    result = await execute_tool(api, "yumi", "list_watches", {})
    assert [row["subject"] for row in result["watches"]] == ["agent-alpha"]


def test_yumi_formats_bridged_watch_guidance():
    assert bridged_thread_context("channel-abc") == ""
    assert bridged_thread_context(None) == ""
    lark = bridged_thread_context("ext-lark-12345678-oc_1")
    assert all(text in lark for text in ("FRONT DESK", "Feishu/Lark", "watch_thread"))
    assert "Slack" in bridged_thread_context("ext-slack-12345678-D0AAA")


@pytest.mark.asyncio
async def test_yumi_distinguishes_a_watch_wake_from_a_person_in_thread_context():
    async def get(path, **_):
        data = {"agents": []} if path == "/v1/discover" else {"title": "Plain", "participants": ["yumi"]}
        return {"ok": True, "data": data}

    api = SimpleNamespace(workspace_id="workspace", get=get)
    assert "automated Watch update" in await thread_context(api, "plain", "system:watch", {})
    human = await thread_context(api, "plain", "human:raphael", {"sender_display_name": "Raphael"})
    assert "talking with: Raphael" in human and "Watch update" not in human
