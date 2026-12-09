# -*- coding: utf-8 -*-
"""
Tests for the LLM-routed multi-agent orchestration.

Tests the route_with_llm function with mocked LLM responses.
"""

import asyncio
import pytest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock, AsyncMock

from app.business.room_recipient_selection import Assign, RoomRecipientSelection
from app.infrastructure.postgres.room_recipient_facts import PostgresRoomRecipientFacts
from app.infrastructure.room_recipient_model import RoomRecipientProvider
from app.models import Channel, ChannelMember, EventRecord, WorkspaceMember, Workspace
from app.services.room_routing import route_with_llm
from app.services.router_model import anthropic_text


def recipient_selection(db, workspace):
    return RoomRecipientSelection(PostgresRoomRecipientFacts(lambda: (db, workspace.id)), RoomRecipientProvider())


async def prepare_room_post(event, context):
    from app.business.room_messages import RoomAddress, RoomFollowUps, RoomPostMessage
    from app.business.room_post_rules import RoomPostRules
    from app.infrastructure.postgres.room_messages import PostgresRoomPosting, open_room_post_scope
    from app.infrastructure.postgres.rooms import PostgresRooms
    from app.infrastructure.postgres.shared_facts import PostgresAccess, PostgresAgents

    extra = context.extra
    workspace = extra["workspace"]
    message = RoomPostMessage(event.id, str(workspace.id), event.type, event.source, RoomAddress(event.target),
                              event.timestamp, event.payload, event.metadata, event.visibility)
    with open_room_post_scope(extra["db"], workspace.id, token=extra.get("token"),
                              bearer=extra.get("bearer_token"), defer_routing=bool(extra.get("defer_routing"))):
        posting = PostgresRoomPosting(MagicMock(spec=RoomFollowUps), object(), object(), object(), object())
        selection = recipient_selection(extra["db"], workspace)
        plan = await RoomPostRules(posting, selection, PostgresRooms(), PostgresAgents(), PostgresAccess()).prepare(message)
    event.payload, event.metadata = plan.message.payload, plan.message.metadata
    return plan


async def route_room_post(event, context):
    await prepare_room_post(event, context)
    return event
from openagents.core.onm_events import Event
from app.event_context import EventContext


def _make_event(source: str, target: str, content: str, message_type: str = "chat") -> Event:
    return Event(
        type="workspace.message.posted",
        source=source,
        target=target,
        payload={"content": content, "message_type": message_type},
        metadata={},
    )


def _mock_anthropic_response(text: str):
    mock_content = MagicMock()
    mock_content.type = "text"
    mock_content.text = text
    mock_response = MagicMock()
    mock_response.content = [mock_content]
    return mock_response


def _mock_openai_response(text: str):
    mock_message = MagicMock()
    mock_message.content = text
    mock_choice = MagicMock()
    mock_choice.message = mock_message
    mock_response = MagicMock()
    mock_response.choices = [mock_choice]
    return mock_response


@pytest.fixture
def multi_agent_workspace(db):
    """Set up a workspace with two agents in a channel."""
    ws = Workspace(name="Test WS", slug="test-ws", password_hash="test-token")
    db.add(ws)
    db.flush()

    db.add(WorkspaceMember(workspace_id=ws.id, agent_name="agent-master", role="master", status="online"))
    db.add(WorkspaceMember(workspace_id=ws.id, agent_name="agent-worker", role="member", status="online"))
    db.flush()

    ch = Channel(workspace_id=ws.id, name="session-test", master_agent="agent-master", status="active")
    db.add(ch)
    db.flush()

    db.add(ChannelMember(channel_id=ch.id, agent_name="agent-master"))
    db.add(ChannelMember(channel_id=ch.id, agent_name="agent-worker"))
    db.flush()

    db.refresh(ch)
    return {"workspace": ws, "channel": ch}


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _thinking_then_text(text: str):
    """Claude 5 models think by default, so a thinking block can come first."""
    return SimpleNamespace(content=[
        SimpleNamespace(type="thinking", thinking="", signature=""),
        SimpleNamespace(type="text", text=text),
    ])


def test_anthropic_text_skips_thinking_blocks():
    assert anthropic_text(_thinking_then_text("next:agent-worker")) == "next:agent-worker"
    assert anthropic_text(SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="")])) == ""


class TestRouteWithLLM:
    """Tests for route_with_llm with Anthropic provider."""

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-sonnet-5-5")
    def test_router_skips_leading_thinking_block(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _thinking_then_text("next:agent-worker")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test", "@agent-worker please do this")

        assert _run(route_with_llm(ch, event, db, ws)) == ["agent-worker"]

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_router_next_agent(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("next:agent-worker")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test", "@agent-worker please do this")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == ["agent-worker"]

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_router_stop(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("stop")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test",
                            "Here's a summary of what @agent-worker found: everything looks good.")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == []

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_router_multiple_agents_picks_first(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        """When the LLM returns comma-separated agents, only the first is used."""
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("next:agent-master,agent-worker")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        # Human sender so the first of the comma-list isn't a self-loop.
        event = _make_event("human:user", "channel/session-test", "Both agents need to act")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == ["agent-master"]

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_router_unknown_agent_filtered(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("next:agent-unknown")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test", "delegate to someone")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == []

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_router_api_failure_returns_stop(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = Exception("API down")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test", "test message")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == []

    @patch("app.services.router_model.get_router_api_key", return_value="")
    def test_router_no_api_key_returns_stop(self, _mock_key, db, multi_agent_workspace):
        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test", "test")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == []

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_router_agent_name_case_insensitive_match(self, _mock_model, _mock_key, mock_get_client, db):
        """Model may return next:julia-robot but the stored agent name is Julia-Robot.
        We must match case-insensitively and return the original-case name."""
        from app.models import Channel, ChannelMember, WorkspaceMember, Workspace
        ws = Workspace(name="case-ws", slug="case-ws", password_hash="t")
        db.add(ws); db.flush()
        db.add(WorkspaceMember(workspace_id=ws.id, agent_name="Julia-Robot", role="master", status="online"))
        db.add(WorkspaceMember(workspace_id=ws.id, agent_name="bary-bot", role="member", status="online"))
        db.flush()
        ch = Channel(workspace_id=ws.id, name="c1", master_agent="Julia-Robot", status="active")
        db.add(ch); db.flush()
        db.add(ChannelMember(channel_id=ch.id, agent_name="Julia-Robot"))
        db.add(ChannelMember(channel_id=ch.id, agent_name="bary-bot"))
        db.flush()
        db.refresh(ch)

        mock_client = MagicMock()
        # Model returns lowercased name (common with OpenAI-compatible endpoints)
        mock_client.messages.create.return_value = _mock_anthropic_response("next:julia-robot")
        mock_get_client.return_value = (mock_client, "anthropic")

        event = _make_event("human:user", "channel/c1", "@Julia-Robot what's up?")
        result = _run(route_with_llm(ch, event, db, ws))
        # Must canonicalize back to the stored case
        assert result == ["Julia-Robot"]

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_router_rejects_self_loop(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        """Router must not return the same agent that just spoke; otherwise
        the agent ends up listed as a target for its own message which
        pre-0.2.106 clients then try to respond to."""
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("next:agent-master")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        # agent-master just sent this message; router must not re-target it
        event = _make_event("openagents:agent-master", "channel/session-test", "some update")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == [], "self-loop must be rejected"


class TestHumanMentionDeterministicRouting:
    """A human @mention is an explicit addressing decision (#333).

    In dynamic/workflow threads every workspace agent tends to be a channel
    participant (the UI's thread picker adds them by default), so letting the
    LLM router re-decide who a "@name" message is for lets bystanders —
    including agents the user never added to the thread — answer instead.
    The mention must win.
    """

    def _dynamic_thread(self, db, multi_agent_workspace):
        """Reopen the fixture channel as a master-less dynamic thread with
        a third participant the user never meant to talk to."""
        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        ch.master_agent = None
        ch.orchestration_mode = "dynamic"
        db.add(WorkspaceMember(workspace_id=ws.id, agent_name="agent-bystander", role="member", status="online"))
        db.add(ChannelMember(channel_id=ch.id, agent_name="agent-bystander"))
        db.flush()
        db.refresh(ch)
        return ws, ch

    @patch("app.infrastructure.room_recipient_model.RoomRecipientProvider.decide", new_callable=AsyncMock)
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    def test_human_mention_bypasses_llm_router(self, _key, mock_router, db, multi_agent_workspace):
        ws, _ch = self._dynamic_thread(db, multi_agent_workspace)
        mock_router.return_value = Assign("agent-bystander")
        event = _make_event("human:user", "channel/session-test", "@agent-worker can you check the logs?")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["agent-worker"]
        mock_router.assert_not_called()

    @patch("app.infrastructure.room_recipient_model.RoomRecipientProvider.decide", new_callable=AsyncMock)
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    def test_human_multiple_mentions_target_all(self, _key, mock_router, db, multi_agent_workspace):
        ws, _ch = self._dynamic_thread(db, multi_agent_workspace)
        mock_router.return_value = Assign("agent-bystander")
        event = _make_event("human:user", "channel/session-test", "@agent-master and @agent-worker please pair on this")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["agent-master", "agent-worker"]
        mock_router.assert_not_called()

    @patch("app.infrastructure.room_recipient_model.RoomRecipientProvider.decide", new_callable=AsyncMock)
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    def test_human_mention_ignores_unknown_agent_names(self, _key, mock_router, db, multi_agent_workspace):
        """A @token that isn't a workspace member isn't a mention — the
        router still decides."""
        ws, _ch = self._dynamic_thread(db, multi_agent_workspace)
        mock_router.return_value = Assign("agent-worker")
        event = _make_event("human:user", "channel/session-test", "@nonexistent-style points, who takes this?")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["agent-worker"]
        mock_router.assert_called_once()

    @patch("app.infrastructure.room_recipient_model.RoomRecipientProvider.decide", new_callable=AsyncMock)
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    def test_agent_mention_still_uses_llm_router(self, _key, mock_router, db, multi_agent_workspace):
        """Only human-authored mentions are deterministic; an agent @mentioning
        a peer mid-message is still a routing decision. (A LEADING @mention
        from an agent is handled earlier by _explicit_agent_targets, so the
        mention here is deliberately not the first token.)"""
        ws, _ch = self._dynamic_thread(db, multi_agent_workspace)
        mock_router.return_value = Assign("agent-master")
        event = _make_event("openagents:agent-worker", "channel/session-test", "finished the scan, @agent-master can take the handoff")
        ctx = EventContext(network_id=str(ws.id), agent_address="openagents:agent-worker", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["agent-master"]
        mock_router.assert_called_once()

    def test_legacy_master_mode_honors_explicit_recipient(self, db, multi_agent_workspace):
        """Retired master mode uses normal addressing semantics."""
        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        ch.orchestration_mode = "master"
        db.flush()
        event = _make_event("human:user", "channel/session-test", "@agent-worker can you check the logs?")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["agent-worker"]


class TestWorkflowMode:
    """'workflow' mode reuses the LLM router but injects a user-authored
    natural-language collaboration plan into the prompt."""

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_plan_injected_into_prompt(self, _m, _k, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("next:agent-worker")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        plan = "First @agent-worker writes tests, then @agent-master reviews."
        event = _make_event("human:user", "channel/session-test", "start the task")

        result = _run(route_with_llm(ch, event, db, ws, workflow_instruction=plan))
        assert result == ["agent-worker"]
        # The plan must appear in the prompt sent to the model.
        sent_prompt = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
        assert plan in sent_prompt
        assert "COLLABORATION PLAN" in sent_prompt

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_dynamic_mode_has_no_plan_block(self, _m, _k, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("stop")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test", "some update")

        _run(route_with_llm(ch, event, db, ws))  # no workflow_instruction
        sent_prompt = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
        assert "COLLABORATION PLAN" not in sent_prompt

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_handle_message_posted_workflow_passes_instruction(self, _m, _k, mock_get_client, db, multi_agent_workspace):
        """mode='workflow' → the channel's stored instruction reaches the prompt."""
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("next:agent-worker")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        ch.orchestration_mode = "workflow"
        ch.orchestration_instruction = "Have @agent-worker do the coding first."
        db.flush()
        event = _make_event("human:user", "channel/session-test", "go")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["agent-worker"]
        sent_prompt = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
        assert "Have @agent-worker do the coding first." in sent_prompt


class TestRouteWithOpenAI:
    """Tests for route_with_llm with OpenAI provider."""

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="gpt-4o-mini")
    def test_openai_router_next_agent(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = _mock_openai_response("next:agent-worker")
        mock_get_client.return_value = (mock_client, "openai")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test", "delegate to worker")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == ["agent-worker"]

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="gpt-4o-mini")
    def test_openai_router_stop(self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace):
        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = _mock_openai_response("stop")
        mock_get_client.return_value = (mock_client, "openai")

        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        event = _make_event("openagents:agent-master", "channel/session-test", "Final summary here.")

        result = _run(route_with_llm(ch, event, db, ws))
        assert result == []


class TestMessagePostedTargetAgents:
    """Room post preparation must ALWAYS set target_agents, even when
    routing decides nobody should respond. Otherwise legacy clients
    interpret missing target_agents as 'broadcast to all' and every
    agent in the channel replies at once.
    """

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_proactive_human_message_stays_silent_when_router_says_stop(
        self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace,
    ):
        """The router can identify human conversation and choose no agent."""
        from app.event_context import EventContext

        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("stop")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        event = _make_event("human:user", "channel/session-test", "how about Julia?")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)

        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["__no_response__"]

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_agent_message_gets_sentinel_on_stop(
        self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace,
    ):
        """Agent-sourced 'stop' still produces the sentinel (no human to satisfy)."""
        from app.event_context import EventContext

        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("stop")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        event = _make_event("openagents:agent-master", "channel/session-test", "done — here is the final answer.")
        ctx = EventContext(network_id=str(ws.id), agent_address="openagents:agent-master", db=db, workspace=ws)

        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["__no_response__"]

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_target_agents_set_on_next(
        self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace,
    ):
        from app.event_context import EventContext

        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response("next:agent-worker")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        event = _make_event("human:user", "channel/session-test", "agent-worker please help")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)

        out = _run(route_room_post(event, ctx))
        assert out.metadata["target_agents"] == ["agent-worker"]

    @patch("app.services.router_model.get_llm_client")
    @patch("app.services.router_model.get_router_api_key", return_value="test-key")
    @patch("app.services.router_model.get_router_model", return_value="claude-haiku-4-5-20251001")
    def test_proactive_human_message_stays_silent_on_llm_failure(
        self, _mock_model, _mock_key, mock_get_client, db, multi_agent_workspace,
    ):
        """A failed classifier must not arbitrarily interrupt a human conversation."""
        from app.event_context import EventContext

        mock_client = MagicMock()
        mock_client.messages.create.side_effect = Exception("router transient failure")
        mock_get_client.return_value = (mock_client, "anthropic")

        ws = multi_agent_workspace["workspace"]
        event = _make_event("human:user", "channel/session-test", "some message")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)

        out = _run(route_room_post(event, ctx))
        assert out.metadata.get("target_agents") == ["__no_response__"]


class TestStopRestsTheThread:
    """A user Stop must end the thread's agent-to-agent turn-taking.

    Killing the CLI processes is not enough on its own: the router hands one
    agent's message to another, so an agent still finishing its post when the
    stop landed wakes the stopped one back up. That was the reported "Stop
    only works on the second press" in a multi-agent thread.
    """

    @staticmethod
    def _add_event(db, ws, *, type_, source, target, payload, ts):
        db.add(EventRecord(
            id=f"ev-{ts}-{source}",
            network_id=str(ws.id),
            type=type_,
            source=source,
            target=target,
            payload=payload,
            metadata_={},
            timestamp=ts,
        ))
        db.flush()

    def _human_message(self, db, ws, ts, content="go"):
        self._add_event(
            db, ws,
            type_="workspace.message.posted",
            source="human:user",
            target="channel/session-test",
            payload={"content": content, "message_type": "chat"},
            ts=ts,
        )

    def _stop(self, db, ws, ts, channel="session-test"):
        payload = {"action": "stop"}
        if channel is not None:
            payload["channel"] = channel
        self._add_event(
            db, ws,
            type_="workspace.agent.control",
            source="human:user",
            target="openagents:agent-worker",
            payload=payload,
            ts=ts,
        )

    def test_agent_message_after_a_stop_wakes_nobody(self, db, multi_agent_workspace):
        ws = multi_agent_workspace["workspace"]
        self._human_message(db, ws, 1_000)
        self._stop(db, ws, 2_000)

        event = _make_event("openagents:agent-worker", "channel/session-test",
                            "I'll read the channel context first.")
        ctx = EventContext(network_id=str(ws.id), agent_address="openagents:agent-worker", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))

        assert out.metadata.get("target_agents") == ["__no_response__"]

    def test_a_human_message_lifts_the_rest(self, db, multi_agent_workspace):
        """The user asking for more is the one thing that restarts the thread."""
        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        ch.orchestration_mode = "master"
        db.flush()
        self._human_message(db, ws, 1_000)
        self._stop(db, ws, 2_000)
        self._human_message(db, ws, 3_000, content="keep going")

        event = _make_event("openagents:agent-worker", "channel/session-test",
                            "@agent-master here is what I found")
        ctx = EventContext(network_id=str(ws.id), agent_address="openagents:agent-worker", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))

        assert out.metadata.get("target_agents") == ["agent-master"]

    def test_a_workspace_wide_stop_rests_every_thread(self, db, multi_agent_workspace):
        """The stop-everything path sends no channel; it still rests this one."""
        ws = multi_agent_workspace["workspace"]
        self._human_message(db, ws, 1_000)
        self._stop(db, ws, 2_000, channel=None)

        event = _make_event("openagents:agent-worker", "channel/session-test", "carrying on")
        ctx = EventContext(network_id=str(ws.id), agent_address="openagents:agent-worker", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))

        assert out.metadata.get("target_agents") == ["__no_response__"]

    def test_a_stop_in_another_channel_is_not_this_thread(self, db, multi_agent_workspace):
        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        ch.orchestration_mode = "master"
        db.flush()
        self._human_message(db, ws, 1_000)
        self._stop(db, ws, 2_000, channel="session-elsewhere")

        event = _make_event("openagents:agent-worker", "channel/session-test",
                            "@agent-master here is what I found")
        ctx = EventContext(network_id=str(ws.id), agent_address="openagents:agent-worker", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))

        assert out.metadata.get("target_agents") == ["agent-master"]

    def test_a_humans_own_message_is_never_gated(self, db, multi_agent_workspace):
        """Pressing Stop and then typing must work — the gate is for agents."""
        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        ch.orchestration_mode = "master"
        db.flush()
        self._stop(db, ws, 2_000)

        event = _make_event("human:user", "channel/session-test", "@agent-master kick things off")
        ctx = EventContext(network_id=str(ws.id), agent_address="human:user", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))

        assert out.metadata.get("target_agents") == ["agent-master"]

    def test_a_mode_change_is_not_a_stop(self, db, multi_agent_workspace):
        """Only `stop` rests the thread; other control events must not."""
        ws = multi_agent_workspace["workspace"]
        ch = multi_agent_workspace["channel"]
        ch.orchestration_mode = "master"
        db.flush()
        self._human_message(db, ws, 1_000)
        self._add_event(
            db, ws,
            type_="workspace.agent.control",
            source="human:user",
            target="openagents:agent-worker",
            payload={"action": "set_mode", "mode": "plan", "channel": "session-test"},
            ts=2_000,
        )

        event = _make_event("openagents:agent-worker", "channel/session-test",
                            "@agent-master here is what I found")
        ctx = EventContext(network_id=str(ws.id), agent_address="openagents:agent-worker", db=db, workspace=ws)
        out = _run(route_room_post(event, ctx))

        assert out.metadata.get("target_agents") == ["agent-master"]


@pytest.mark.parametrize('human_request', [True, False])
@pytest.mark.parametrize('provider,model', [
    ('openai', 'DeepSeek-V4.1-flash'),
    ('openai', 'gpt-4o-mini'),
    ('anthropic', 'claude-haiku-4-5-20251001'),
])
def test_routing_budget_and_provider_specific_thinking(
    db, multi_agent_workspace, monkeypatch, provider, model, human_request,
):
    """Both human classification and agent handoffs use the corrected request."""
    from app.services import router_model
    client = MagicMock()
    client.chat.completions.create.return_value = _mock_openai_response('next:agent-worker')
    client.messages.create.return_value = _mock_anthropic_response('next:agent-worker')
    monkeypatch.setattr(router_model, 'get_llm_client', lambda: (client, provider))
    monkeypatch.setattr(router_model, 'get_router_api_key', lambda: 'test-key')
    monkeypatch.setattr(router_model, 'get_router_model', lambda: model)
    event = _make_event('human:user' if human_request else 'openagents:agent-master',
                        'channel/session-test', 'Did you open the page?')
    result = _run(route_with_llm(multi_agent_workspace['channel'], event, db,
                                 multi_agent_workspace['workspace'], allow_human_stop=human_request))
    assert result == ['agent-worker']
    create = client.chat.completions.create if provider == 'openai' else client.messages.create
    kwargs = create.call_args.kwargs
    assert kwargs['max_tokens'] == 256
    if model.startswith('DeepSeek'):
        assert kwargs['extra_body'] == {'thinking': {'type': 'disabled'}}
    else:
        assert 'extra_body' not in kwargs


class TestRoutingConversationEvidence:
    def _capture(self, db, fixture, event, **kwargs):
        client = MagicMock()
        client.messages.create.return_value = _mock_anthropic_response('stop')
        with patch('app.services.router_model.get_router_api_key', return_value='test'), \
             patch('app.services.router_model.get_llm_client', return_value=(client, 'anthropic')):
            _run(route_with_llm(fixture['channel'], event, db, fixture['workspace'], **kwargs))
        return client.messages.create.call_args.kwargs['messages'][0]['content']

    def test_history_filters_noise_before_limit_and_excludes_current_future(self, db, multi_agent_workspace):
        import json
        ws = multi_agent_workspace['workspace']
        def add(id, ts, source='human:alice', kind='chat', metadata=None, target='channel/session-test', network=None):
            db.add(EventRecord(id=id, network_id=network or ws.id, type='workspace.message.posted',
                source=source, target=target, timestamp=ts,
                payload={'content':id,'message_type':kind}, metadata_=metadata or {}))
        for n in range(8):
            add(f'chat-{n}',100+n,source='openagents:agent-worker' if n%2 else 'human:alice')
        for n in range(30):add(f'noise-{n}',200+n,source='openagents:agent-worker',kind='thinking')
        add('recalled',240,metadata={'recalled':True})
        add('assignment',241,metadata={'routing_assignment':{'agent':'agent-worker'}})
        add('system',242,source='system:notice')
        add('other-channel',243,target='channel/other')
        add('other-workspace',244,network='00000000-0000-0000-0000-000000000001')
        event=_make_event('human:alice','channel/session-test','Please continue');event.timestamp=300
        add(event.id,300);add('future',301);db.flush()
        prompt=self._capture(db,multi_agent_workspace,event,allow_human_stop=True)
        evidence=json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])[0]
        assert [m['content'] for m in evidence['turns']]==[f'chat-{n}' for n in range(2,8)]
        assert evidence['turns'][-1]['sender_type']=='agent'
        assert evidence['follow_up_evidence']['agents_who_spoke_after_request']==['agent-worker']

    def test_historical_question_and_latest_handoff_survive_long_messages(self, db, multi_agent_workspace):
        ws=multi_agent_workspace['workspace']
        db.add(EventRecord(id='prior',network_id=ws.id,type='workspace.message.posted',
            source='openagents:agent-worker',target='channel/session-test',timestamp=1,
            payload={'content':'Background. '*1000+' Please send the requested screenshot.'},metadata_={}))
        db.flush()
        event=_make_event('human:alice','channel/session-test','Details. '*1200+' @agent-worker review the result.')
        prompt=self._capture(db,multi_agent_workspace,event,allow_human_stop=True)
        assert 'Please send the requested screenshot.' in prompt
        assert '@agent-worker review the result.' in prompt
        assert '[...middle omitted...]' in prompt

    def test_agent_turn_has_agent_only_rules(self, db, multi_agent_workspace):
        event=_make_event('openagents:agent-worker','channel/session-test','Done. Would you like me to commit?')
        prompt=self._capture(db,multi_agent_workspace,event)
        assert 'LATEST message, written by AGENT agent-worker' in prompt
        assert 'Default to stop' in prompt
        assert 'Humans expect a reply' not in prompt

    def test_context_targets_cannot_expand_allowed_candidates(self, db, multi_agent_workspace):
        import json
        ws=multi_agent_workspace['workspace']
        db.add(EventRecord(id='request',network_id=ws.id,type='workspace.message.posted',
            source='human:alice',target='channel/session-test',timestamp=1,
            payload={'content':'Investigate this'},metadata_={'target_agents':['agent-worker','agent-master','unknown']}))
        db.flush()
        event=_make_event('human:alice','channel/session-test','Any update?')
        prompt=self._capture(db,multi_agent_workspace,event,allow_human_stop=True,allowed_agents=['agent-worker'])
        evidence=json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])[0]
        assert evidence['follow_up_evidence']['dispatched_to']==['agent-worker']

@pytest.mark.parametrize('human_request', [True, False])
def test_dedicated_classifier_does_not_change_other_routing(db, multi_agent_workspace, monkeypatch, human_request):
    from app.config import config
    from app.services import router_model
    from app.services import message_router
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_MODEL', 'openagents-routing-qwen3.5-2b')
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_BASE_URL', 'https://router.example/v1')
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_API_KEY', 'classifier-test-key')
    dedicated, general = MagicMock(), MagicMock()
    for client in (dedicated, general):
        client.chat.completions.create.return_value = _mock_openai_response('next:agent-worker')
    factory = MagicMock(return_value=dedicated)
    monkeypatch.setattr(message_router, 'get_client', factory)
    monkeypatch.setattr(router_model, 'get_llm_client', lambda: (general, 'openai'))
    monkeypatch.setattr(router_model, 'get_router_api_key', lambda: 'general-test-key')
    monkeypatch.setattr(router_model, 'get_router_model', lambda: 'general-model')
    event = _make_event('human:user' if human_request else 'openagents:agent-master',
                        'channel/session-test', 'Please open the page')
    assert _run(route_with_llm(multi_agent_workspace['channel'], event, db,
                multi_agent_workspace['workspace'], allow_human_stop=human_request)) == ['agent-worker']
    if human_request:
        factory.assert_called_once_with('https://router.example/v1', 'classifier-test-key')
        general.chat.completions.create.assert_not_called()
        args = dedicated.chat.completions.create.call_args.kwargs
        assert args['model'] == 'openagents-routing-qwen3.5-2b'
        assert args['max_tokens'] == 500
        assert args['temperature'] == 0
        assert 'extra_body' not in args
    else:
        factory.assert_not_called()
        assert general.chat.completions.create.call_args.kwargs['model'] == 'general-model'


@pytest.fixture
def classifier_clients(monkeypatch):
    from app.config import config
    from app.services import router_model
    from app.services import message_router
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_MODEL', 'dedicated-model')
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_BASE_URL', 'https://router.example/v1')
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_API_KEY', 'dedicated-key')
    primary, backup = MagicMock(), MagicMock()
    backup.with_options.return_value = backup
    backup.chat.completions.create.return_value = _mock_openai_response('next:agent-worker')
    factory = MagicMock(return_value=primary)
    monkeypatch.setattr(message_router, 'get_client', factory)
    general_factory = MagicMock(return_value=(backup, 'openai'))
    monkeypatch.setattr(router_model, 'get_llm_client', general_factory)
    monkeypatch.setattr(router_model, 'get_router_api_key', lambda: 'backup-key')
    monkeypatch.setattr(router_model, 'get_router_model', lambda: 'DeepSeek-V4.1-flash')
    return primary, backup, factory, general_factory


def classify_human(db, workspace):
    event = _make_event('human:user', 'channel/session-test', 'Please open the page')
    result = _run(route_with_llm(workspace['channel'], event, db,
        workspace['workspace'], allow_human_stop=True, allowed_agents=['agent-worker']))
    return result, event


@pytest.mark.parametrize('failure', ['http530', 'timeout', 'empty', 'malformed', 'forbidden_agent', 'missing_key'])
def test_classifier_falls_back_to_general_router(db, multi_agent_workspace, monkeypatch, classifier_clients, failure):
    from app.config import config
    import httpx
    from openai import InternalServerError, APITimeoutError
    primary, backup, factory, _ = classifier_clients
    request = httpx.Request('POST', 'https://router.example/v1/chat/completions')
    if failure == 'http530':
        primary.chat.completions.create.side_effect = InternalServerError('Tunnel unavailable',
            response=httpx.Response(530, request=request), body=None)
    elif failure == 'timeout':
        primary.chat.completions.create.side_effect = APITimeoutError(request=request)
    elif failure == 'missing_key':
        monkeypatch.setattr(config, 'MESSAGE_ROUTER_API_KEY', '')
        factory.side_effect = ValueError('Missing dedicated credentials')
    else:
        primary.chat.completions.create.return_value = _mock_openai_response(
            {'empty': None, 'malformed': 'I suggest agent-worker', 'forbidden_agent': 'next:agent-master'}[failure])
    result, event = classify_human(db, multi_agent_workspace)
    assert result == ['agent-worker']
    assert event.metadata['routing_decision'] == 'assign'
    assert not event.metadata.get('router_unavailable')
    factory.assert_called_once_with('https://router.example/v1', '' if failure == 'missing_key' else 'dedicated-key')
    backup.with_options.assert_called_once_with(timeout=15, max_retries=0)
    backup.chat.completions.create.assert_called_once()
    args = backup.chat.completions.create.call_args.kwargs
    assert args['model'] == 'DeepSeek-V4.1-flash'
    assert args['max_tokens'] == 256
    assert args['temperature'] == 0
    assert args['extra_body'] == {'thinking': {'type': 'disabled'}}
    if failure != 'missing_key':
        assert args['messages'] == primary.chat.completions.create.call_args.kwargs['messages']


@pytest.mark.parametrize('decision,expected', [('stop', []), ('ask', []), ('next:agent-worker', ['agent-worker'])])
def test_valid_classifier_decision_never_uses_backup(db, multi_agent_workspace, classifier_clients, decision, expected):
    primary, backup, _, general_factory = classifier_clients
    primary.chat.completions.create.return_value = _mock_openai_response(decision)
    result, event = classify_human(db, multi_agent_workspace)
    assert result == expected
    assert event.metadata['routing_decision'] == ('assign' if expected else decision)
    general_factory.assert_not_called()


@pytest.mark.parametrize('backup_failure', ['exception', 'empty', 'forbidden_agent', 'missing_key'])
def test_both_routers_fail_safely(db, multi_agent_workspace, monkeypatch, classifier_clients, backup_failure):
    from app.services import router_model
    primary, backup, _, general_factory = classifier_clients
    primary.chat.completions.create.side_effect = RuntimeError('unavailable')
    if backup_failure == 'exception':
        backup.chat.completions.create.side_effect = RuntimeError('unavailable')
    elif backup_failure == 'missing_key':
        monkeypatch.setattr(router_model, 'get_router_api_key', lambda: '')
    else:
        backup.chat.completions.create.return_value = _mock_openai_response(
            '' if backup_failure == 'empty' else 'next:agent-master')
    result, event = classify_human(db, multi_agent_workspace)
    assert result == []
    assert event.metadata['routing_decision'] == 'ask'
    assert event.metadata['router_unavailable'] is True
    assert primary.chat.completions.create.call_count == 1
    assert backup.chat.completions.create.call_count == (0 if backup_failure == 'missing_key' else 1)


def test_anthropic_backup(db, multi_agent_workspace, classifier_clients, monkeypatch):
    from app.services import router_model
    primary, backup, _, _ = classifier_clients
    primary.chat.completions.create.side_effect = RuntimeError('unavailable')
    monkeypatch.setattr(router_model, 'get_llm_client', lambda: (backup, 'anthropic'))
    monkeypatch.setattr(router_model, 'get_router_model', lambda: 'claude-haiku')
    backup.messages.create.return_value = _mock_anthropic_response('next:agent-worker')
    result, _ = classify_human(db, multi_agent_workspace)
    assert result == ['agent-worker']
    assert backup.messages.create.call_args.kwargs['model'] == 'claude-haiku'
    assert 'extra_body' not in backup.messages.create.call_args.kwargs
    backup.chat.completions.create.assert_not_called()


@pytest.fixture
def decisions_router(monkeypatch, classifier_clients):
    """MESSAGE_ROUTER_API=decisions with a decisions model in front of the chat backup."""
    from app.config import config
    from app.services import message_router
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_API', 'decisions')
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_MODEL', '~typesafe/jev-latest')
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_BASE_URL', 'https://openrouter.example/api/alpha')
    decide = MagicMock(return_value='agent-worker')
    monkeypatch.setattr(message_router, 'decide', decide)
    return decide, classifier_clients


def test_decisions_model_picks_the_recipient(db, multi_agent_workspace, decisions_router):
    decide, (primary, backup, factory, _) = decisions_router
    result, event = classify_human(db, multi_agent_workspace)
    assert result == ['agent-worker']
    backup.chat.completions.create.assert_not_called()
    factory.assert_not_called()
    base_url, key, model, state, criteria, instructions = decide.call_args.args
    assert (base_url, key, model) == ('https://openrouter.example/api/alpha', 'dedicated-key', '~typesafe/jev-latest')
    assert set(criteria) == {'agent-worker', 'stop', 'ask'}
    assert 'LATEST message from HUMAN' in state and 'Please open the page' in state


@pytest.mark.parametrize('choice', ['stop', 'ask'])
def test_decisions_model_can_hold_the_message(db, multi_agent_workspace, decisions_router, choice):
    decide, (_, backup, _, _) = decisions_router
    decide.return_value = choice
    result, event = classify_human(db, multi_agent_workspace)
    assert result == []
    assert event.metadata['routing_decision'] == choice
    backup.chat.completions.create.assert_not_called()


def test_decisions_failure_falls_back_to_general_router(db, multi_agent_workspace, decisions_router):
    decide, (_, backup, _, _) = decisions_router
    decide.side_effect = ValueError('Decisions model returned no usable choice')
    result, _ = classify_human(db, multi_agent_workspace)
    assert result == ['agent-worker']
    backup.chat.completions.create.assert_called_once()


def test_decide_reads_the_choice(monkeypatch):
    import httpx
    from app.services import message_router
    sent = {}

    def post(url, headers, json, timeout):
        sent.update(url=url, auth=headers['Authorization'], body=json)
        return httpx.Response(200, json={'answers': {'recipient': {
            'type': 'choice', 'choice': 'grok', 'probabilities': {'grok': 0.9, 'stop': 0.1}, 'confidence': 0.9}}},
            request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx, 'post', post)
    got = message_router.decide('https://openrouter.ai/api/alpha/', 'k', '~typesafe/jev-latest', 'state',
                                {'grok': 'news', 'stop': 'none'}, 'Who?')
    assert got == 'grok'
    assert sent['url'] == 'https://openrouter.ai/api/alpha/decisions'
    assert sent['auth'] == 'Bearer k'
    assert sent['body']['questions']['recipient']['type'] == 'choice'


@pytest.mark.parametrize('answer', [{'type': 'refusal'}, {'type': 'choice', 'choice': 'someone-else'}, None])
def test_decide_refuses_unusable_answers(monkeypatch, answer):
    import httpx
    from app.services import message_router
    body = {'answers': {'recipient': answer}} if answer else {'answers': {}}
    monkeypatch.setattr(httpx, 'post', lambda url, **kw: httpx.Response(200, json=body, request=httpx.Request('POST', url)))
    with pytest.raises(ValueError):
        message_router.decide('https://x/api/alpha', 'k', 'm', 's', {'grok': 'news', 'stop': 'none'}, 'Who?')
