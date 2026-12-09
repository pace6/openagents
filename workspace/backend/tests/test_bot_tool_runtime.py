"""The bot tool adapter's handoff to the hosted runtime."""

import pytest

from app.business.bot_posts import BotAnswerTarget, BotPostDelivery, BotPostRefused
from app.business.bot_tools import BotToolActor
from app.business.room_post_rules import require_message_target
from app.infrastructure.bot_post_runtime import HostedBotPostRuntime
from app.infrastructure.postgres.conversations import open_read_scope
from app.services import cloud_agent


@pytest.mark.asyncio
async def test_bot_tool_post_passes_an_explicitly_empty_recipient_list(monkeypatch):
    """BotPostRuntime.post preserves an explicit choice to wake nobody."""
    calls = []

    async def post(_db, workspace, target, sender, text, depth, **details):
        calls.append((workspace, target, sender, text, details["explicit_targets"]))

    monkeypatch.setattr(cloud_agent, "_post_response", post)
    bot = BotToolActor("dot", "team", "dot", "owner@bot-tools.test")
    delivery = BotPostDelivery(bot, BotAnswerTarget("channel/sales", None, None, 0), "One.", [], [], True)
    with open_read_scope(None, bot.workspace_id):
        await HostedBotPostRuntime().post(delivery, reply=False)

    assert calls == [("team", "channel/sales", "dot", "One.", [])]


@pytest.mark.asyncio
async def test_bot_reply_runtime_returns_the_invalid_target_refusal(monkeypatch):
    """BotPostRuntime.post translates a reply rejected by the hosted post entry."""
    async def post(_db, workspace, target, sender, text, depth, *, trigger_source, **details):
        require_message_target(trigger_source)

    monkeypatch.setattr(cloud_agent, "_post_response", post)
    bot = BotToolActor("grok", "team", "grok", "owner@bot-tools.test")
    delivery = BotPostDelivery(bot, BotAnswerTarget("openagents:grok", "core", "wake", 0),
                              "A reply.", [], None, False)
    with open_read_scope(None, bot.workspace_id), pytest.raises(BotPostRefused, match="target must be a room"):
        await HostedBotPostRuntime().post(delivery, reply=True)
