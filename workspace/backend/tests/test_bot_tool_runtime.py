"""The bot tool adapter's handoff to the hosted runtime."""

import pytest

from app.business.bot_posts import BotAnswerTarget, BotPostDelivery
from app.business.bot_tools import BotToolActor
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
