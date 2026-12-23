"""When a bot replies (Pixel Team #72): every channel a bot is told through
carries the rule, and what is no reply is never posted, while an empty answer
for any other reason reaches the room as an error."""

import asyncio
import types
import uuid

import pytest
from sqlalchemy import select

from app.config import config
from app.models import EventRecord
from app.services import cloud_agent, dots_agent, hermes_agent, reply_rule, yumi
from app.services import grokbot_agent as grok

HUMAN = "human:user@example.com"
BOT = "helper"
DM = f"openagents:{BOT}"
OWNERS_PROMPT = "You are the team's helper."


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch):
    import app.services.integrations as integrations
    import app.services.push as push
    from app.read_composition import WatchFollowUpRunner
    import app.services.workflow as workflow

    monkeypatch.setattr(push, "deliver_room_push", lambda *_a, **_k: None)
    monkeypatch.setattr(workflow, "advance_workflow", lambda *_a, **_k: None)
    monkeypatch.setattr(integrations, "relay_for_event", lambda *_a, **_k: None)
    monkeypatch.setattr(WatchFollowUpRunner, "wake_watchers", lambda *_a, **_k: None)


def _trigger(content="what is due today?", reaction=False):
    metadata = {"acting_for": "user@example.com", "target_agents": [BOT]}
    if reaction:
        metadata["reaction"] = {"message_id": "bot-msg", "emoji": "👍", "by": "user@example.com", "text": content}
    return {"id": f"evt-{uuid.uuid4().hex}", "type": "workspace.message.posted", "source": HUMAN, "target": DM,
            "payload": {"content": content, "message_type": "chat"}, "timestamp": 100, "metadata": metadata}


def _cfg(category="chat"):
    return types.SimpleNamespace(agent_name=BOT, provider="openai", model="test-model", api_key="k", base_url=None,
                                 system_prompt=OWNERS_PROMPT, max_tokens=32, category=category)


def _posted(db, workspace):
    db.expire_all()
    return db.execute(select(EventRecord).where(
        EventRecord.network_id == workspace["id"], EventRecord.source == DM,
    )).scalars().all()


# -- What each channel tells the bot -------------------------------------------


def test_the_mcp_servers_instructions_carry_the_rule():
    for instructions in (grok._INSTRUCTIONS, dots_agent._INSTRUCTIONS):
        assert reply_rule.SERVER in instructions
        assert "post_reply once" not in instructions
    for tools in (grok._TOOLS, dots_agent._TOOLS):
        post = next(t for t in tools if t["name"] == "workspace_post_reply")["description"]
        assert "at most once" in post and "to a person as in any conversation" in post
        assert "to a bot only when its message calls for an answer" in post


def test_the_prompts_owners_paste_carry_the_rule():
    for prompt in (grok.routine_prompt("Pace6", "kokkok"), dots_agent.subscribe_prompt("golf")):
        assert reply_rule.STANDING in prompt
        assert "saying whether you answered" in prompt and "post_reply once" not in prompt


def test_the_thread_ends_with_the_rule_whether_the_bot_posts_or_not():
    text = reply_rule.thread_end("this same reference", reaction=False)
    assert text.startswith(
        "Reply with workspace_post_reply and this same reference, at most once. When a person addresses you "
        "(a question, a request, a remark or a joke), reply as you normally would in a conversation, naturally "
        "and briefly. When a bot addresses you, reply only when there is a reason to: answering a question, "
        "reporting a result or that you are stuck, or correcting something wrong. Never acknowledge or thank a "
        "bot. Otherwise post nothing.")
    # Pixel Team #72, reopened: people get a normal conversation, not silence.
    assert "preferred choice" not in text
    assert '"No reply needed."' in text and "After posting" not in text
    assert reply_rule.thread_end("this same reference", reaction=True).startswith(
        "If a reply helps (a correction, the missing piece, a question back), post it with workspace_post_reply "
        "and this same reference; otherwise post nothing.")


def test_a_chat_bots_prompt_is_its_owners_with_the_rule_after_it(db, workspace, monkeypatch):
    prompts = []

    async def completion(**kwargs):
        prompts.append(kwargs["system_prompt"])
        return "Two invoices."

    monkeypatch.setattr(cloud_agent, "chat_completion", completion)
    asyncio.run(cloud_agent._invoke_chat_agent(db, workspace["id"], _trigger(), _cfg(), 0))
    asyncio.run(cloud_agent._invoke_chat_agent(db, workspace["id"], _trigger(reaction=True), _cfg(), 0))
    # A reaction's trigger carries its own rule (bot_reactions.py).
    assert prompts == [f"{OWNERS_PROMPT}\n\n{reply_rule.ANSWER}", OWNERS_PROMPT]
    assert "NO_REPLY" in reply_rule.ANSWER and "Never acknowledge or thank a bot" in reply_rule.ANSWER
    assert "When a person addresses you" in reply_rule.ANSWER and "a joke" in reply_rule.ANSWER


def test_a_pixel_bot_run_is_told_the_rule(db, workspace, monkeypatch):
    told = []

    async def run(target, text, session_key, event_id, notes):
        told.append(text)
        return "NO_REPLY"

    monkeypatch.setattr(hermes_agent, "_run", run)
    target = hermes_agent.RunTarget(root="https://pixelbot.test/v1", api_key="k")
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], _trigger(), types.SimpleNamespace(agent_name=BOT),
                                              0, target))
    assert reply_rule.ANSWER in told[0]
    assert _posted(db, workspace) == []


def test_a_pixel_bot_run_that_finished_with_nothing_to_say_posts_nothing(db, workspace, monkeypatch):
    # It used to post "(Pixel Bot finished without a reply)".
    async def run(*_a):
        return ""

    monkeypatch.setattr(hermes_agent, "_run", run)
    target = hermes_agent.RunTarget(root="https://pixelbot.test/v1", api_key="k", label="Pixel Bot")
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], _trigger(), types.SimpleNamespace(agent_name=BOT),
                                              0, target))
    assert _posted(db, workspace) == []


# -- A bot whose answer the server posts (the tool loop) ------------------------


def _assistant(monkeypatch, answers, max_iters=4):
    """chat_completion_tools answers from ``answers`` in turn; the prompts it was given."""
    prompts = []
    rounds = iter(answers)

    async def completion(**kwargs):
        prompts.append(kwargs["system_prompt"])
        return dict(next(rounds))

    async def nothing(*_a, **_k):
        return ""

    async def no_members(*_a, **_k):
        return []

    async def tool(*_a, **_k):
        return {"ok": True}

    monkeypatch.setattr(cloud_agent, "chat_completion_tools", completion)
    monkeypatch.setattr(config, "YUMI_MAX_TOOL_ITERATIONS", max_iters)
    monkeypatch.setattr(yumi, "resolve_model", lambda _cfg: "test-model")
    monkeypatch.setattr(yumi, "resolve_credentials", lambda _cfg: ("k", None))
    monkeypatch.setattr(yumi, "workspace_state_summary", nothing)
    monkeypatch.setattr(yumi, "thread_context", nothing)
    monkeypatch.setattr(yumi, "workspace_member_names", no_members)
    monkeypatch.setattr(yumi, "build_tools", lambda: [])
    monkeypatch.setattr(yumi, "execute_tool", tool)
    return prompts


def _stop(content):
    return {"role": "assistant", "content": content, "finish_reason": "stop"}


_TOOL_CALL = {"role": "assistant", "content": "", "finish_reason": "tool_calls",
              "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_threads", "arguments": "{}"}}]}


def test_an_assistants_prompt_carries_the_rule_and_its_answer_is_posted(db, workspace, monkeypatch):
    prompts = _assistant(monkeypatch, [_TOOL_CALL, _stop("Two invoices are due.")])
    asyncio.run(cloud_agent._invoke_assistant_agent(db, workspace["id"], _trigger(), _cfg("assistant"), 0))
    assert all(p.startswith(OWNERS_PROMPT) and p.endswith(reply_rule.ANSWER) for p in prompts) and len(prompts) == 2
    (reply,) = _posted(db, workspace)
    assert reply.payload["content"] == "Two invoices are due."


@pytest.mark.parametrize("answer", ["NO_REPLY", "  NO_REPLY\n", "", "  "])
def test_no_reply_and_an_empty_answer_that_stopped_are_not_posted(db, workspace, monkeypatch, answer):
    _assistant(monkeypatch, [_stop(answer)])
    asyncio.run(cloud_agent._invoke_assistant_agent(db, workspace["id"], _trigger(), _cfg("assistant"), 0))
    assert _posted(db, workspace) == []


def test_no_reply_inside_a_sentence_is_a_reply(db, workspace, monkeypatch):
    _assistant(monkeypatch, [_stop("I would say NO_REPLY here.")])
    asyncio.run(cloud_agent._invoke_assistant_agent(db, workspace["id"], _trigger(), _cfg("assistant"), 0))
    (reply,) = _posted(db, workspace)
    assert reply.payload["content"] == "I would say NO_REPLY here."


@pytest.mark.parametrize("answers, said", [
    ([{"role": "assistant", "content": "", "finish_reason": "length"}], "ran out of tokens"),
    ([{"role": "assistant", "content": "", "finish_reason": "content_filter"}], "content filter"),
    ([_TOOL_CALL, _TOOL_CALL], "still calling tools after 2 rounds"),
])
def test_an_empty_answer_for_any_other_reason_is_a_failed_run(db, workspace, monkeypatch, answers, said):
    """HostedRunners.run: the assistant's empty answer that did not stop is a failure, not shown as is;
    run_hosted frames and posts it (tests/unit/test_run_hosted.py)."""
    from app.business.hosted_run import Failed, HostedConfig, HostedItem
    from app.infrastructure.agent_runtimes.hosted_runners import CloudRunners
    from app.infrastructure.postgres.conversations import open_read_scope

    _assistant(monkeypatch, answers, max_iters=2)

    async def started(_run_id):
        pass

    with open_read_scope(db, workspace["id"]):
        outcome = asyncio.run(CloudRunners().run(
            HostedConfig(BOT, "openai", "test-model", _cfg("assistant")), HostedItem(workspace["id"], _trigger(), 0),
            started, lambda: None))
    assert isinstance(outcome, Failed) and not outcome.as_is and said in outcome.text
    assert _posted(db, workspace) == []
