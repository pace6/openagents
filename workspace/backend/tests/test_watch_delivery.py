"""The hosted Watch delivery adapter sends the saved wake snapshot."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from app import cache
from app.business.watches import SavedWake
from app.infrastructure.watch_delivery import WatchWakeDelivery
from app.services import cloud_agent, event_delivery


def test_publish_clears_the_poll_cache_then_sends_the_saved_wake_to_the_workspace_feed(monkeypatch):
    """WatchDelivery.publish clears the message poll cache and publishes the saved wake once."""
    effects = []
    monkeypatch.setattr(cache, "delete_key", lambda key: effects.append(("cleared", key)))
    monkeypatch.setattr(cache, "publish_event",
                        lambda channel, data: effects.append(("published", channel, json.loads(data))))
    wake = SavedWake("wake", "workspace.message.posted", "system:watch", "channel/origin",
                     {"content": "Watch update"}, {"target_agents": ["watcher"]}, 1)

    WatchWakeDelivery(AsyncMock()).publish("workspace", wake)

    keys = [key for pair in event_delivery.poll_cache_keys_for("workspace", "workspace.message.posted") for key in pair]
    assert effects[:-1] == [("cleared", key) for key in keys]
    assert effects[-1] == ("published", "ws:workspace:events", {
        "id": "wake", "type": "workspace.message.posted", "source": "system:watch", "target": "channel/origin",
        "payload": {"content": "Watch update"}, "metadata": {"target_agents": ["watcher"]}, "timestamp": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [True, False], ids=["follow-up", "expiry"])
async def test_dispatch_invokes_the_hosted_bot_once_with_the_saved_wake(wait):
    """WatchDelivery.dispatch waits for a follow-up and schedules an expiry."""
    invoke = AsyncMock()
    delivery = WatchWakeDelivery(invoke)
    wake = SavedWake("wake", "workspace.message.posted", "system:watch", "channel/origin",
                     {"content": "Watch update"}, {"watch": {"kind": "completed" if wait else "expired"}}, 1)
    await delivery.dispatch("workspace", wake, wait=wait)
    if not wait:
        await asyncio.sleep(0)
    invoke.assert_awaited_once()
    workspace, snapshot = invoke.await_args.args
    assert (workspace, snapshot["id"]) == ("workspace", wake.id)


@pytest.mark.asyncio
async def test_watch_dispatch_honours_the_hosted_depth_cap(monkeypatch, caplog):
    """WatchDelivery.dispatch hands the original depth to the hosted runtime."""
    invocations = []

    async def invoke_target(workspace, event, agent, depth):
        invocations.append((workspace, event["id"], agent, depth))

    monkeypatch.setattr(cloud_agent.config, "CLOUD_AGENT_MAX_DEPTH", 3)
    monkeypatch.setattr(cloud_agent, "_invoke_target", invoke_target)
    wake = SavedWake("wake", "workspace.message.posted", "system:watch", "channel/same-reader",
                     {"content": "Initial answer"}, {"target_agents": ["watcher"], "cloud_agent_depth": 3}, 1)

    await WatchWakeDelivery(cloud_agent._invoke_cloud_agents).dispatch("workspace", wake, wait=True)

    assert invocations == []
    assert [entry.getMessage() for entry in caplog.records] == ["cloud_agent: max depth 3 reached, skipping"]
