"""A bot that the Workspace runs works on a message (business/use_cases/run_hosted.py)."""

import asyncio

import pytest

from app.business.hosted_run import (
    Cancelled, Completed, Failed, HostedConfig, HostedItem, NoAnswer, RunRecord, Unconfirmed,
)
from app.business.room_names import ASSISTANT_ROOM_PREFIX
from app.business.use_cases.run_hosted import RunHosted
from tests.fakes.hosted_runs import Configs, Errors, Presence, Records, Runners, Work, Workspaces

NOTE = f"channel/{ASSISTANT_ROOM_PREFIX}abc"


def _use_case(log, outcome=Completed(), provider="openai", run_id=None, configured=True):
    configs = {"pixa": HostedConfig("pixa", provider, "m-1", object())} if configured else {}
    return RunHosted(Work(log), Configs(configs), Runners(log, outcome, run_id), Presence(log), Records(log),
                     Errors(log), Workspaces())


def _item(target="channel/sales", reaction=False, trigger_id="e1"):
    metadata = {"reaction": {"message_id": "m"}} if reaction else {}
    trigger = {"target": target, "source": "human:a@b.test", "metadata": metadata}
    if trigger_id:
        trigger["id"] = trigger_id
    return HostedItem("ws", trigger, 0)


@pytest.mark.parametrize("outcome, after", [
    (Completed(), []),
    (Failed("down", False), ["rollback", ("post", "pixa", "Failed to get a response from openai/m-1: down")]),
], ids=["completed", "failed"])
def test_the_agent_is_working_in_the_room_only_while_its_runner_runs(outcome, after):
    log = []
    asyncio.run(_use_case(log, outcome).run_hosted(_item(), "pixa"))
    assert log == [("busy", "pixa", "sales"), "run", ("idle", "pixa", "sales")] + after


@pytest.mark.parametrize("trigger_id, target, recorded, room", [
    ("e1", "channel/sales", True, "sales"),
    (None, "channel/sales", False, "sales"),
    ("e1", "channel/gone", True, None),
], ids=["recorded", "no-trigger-id", "no-busy-room"])
def test_a_run_the_far_side_took_is_recorded_until_it_ends(trigger_id, target, recorded, room):
    log = []
    item = _item(target, trigger_id=trigger_id)
    asyncio.run(_use_case(log, run_id="run-9").run_hosted(item, "pixa"))
    records = [("started", RunRecord("e1", "ws", "pixa", "run-9", item.trigger, 0)), ("finished", "e1")]
    marks = ([("busy", "pixa", room)], [("idle", "pixa", room)]) if room else ([], [])
    assert log == marks[0] + ["run"] + (records if recorded else []) + marks[1]


@pytest.mark.parametrize("outcome, provider, target, reaction, posts", [
    (Failed("x" * 600, True), "changbot", "channel/sales", False, [("post", "pixa", "x" * 500)]),
    (Failed("y" * 300, False), "openai", "channel/sales", False,
     [("post", "pixa", "Failed to get a response from openai/m-1: " + "y" * 200)]),
    (Failed("", False), "openai", "channel/sales", False,
     [("post", "pixa", "Failed to get a response from openai/m-1: Unknown error")]),
    (Failed("down", False), "openai", "channel/sales", True, []),
    (Unconfirmed(), "grokbot", "channel/sales", False,
     [("post-unconfirmed", "pixa", "The bot received the message but hasn't confirmed it yet.")]),
    (Unconfirmed(), "grokbot", "channel/sales", True, []),
    (NoAnswer(), "openai", "channel/sales", False, [("post", "pixa", "The AI model didn't answer in time.")]),
    (NoAnswer(), "openai", "channel/sales", True, []),
    (Cancelled(), "hermes", NOTE, False, [("post", "pixa", "The run was cancelled")]),
    (Cancelled(), "changbot", NOTE, True, [("post", "pixa", "The run was cancelled")]),
    (Cancelled(), "openai", NOTE, False, []),
    (Cancelled(), "hermes", "channel/sales", False, []),
], ids=["failed-shown-as-is", "failed-framed", "failed-without-text", "failed-reaction",
        "unconfirmed", "unconfirmed-reaction", "no-answer", "no-answer-reaction",
        "cancelled-note-hermes", "cancelled-note-changbot", "cancelled-note-other", "cancelled-room"])
def test_a_run_that_did_not_complete_posts_after_the_agent_is_idle(outcome, provider, target, reaction, posts):
    log = []
    run = _use_case(log, outcome, provider).run_hosted(_item(target, reaction=reaction), "pixa")
    if isinstance(outcome, Cancelled):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run)
    else:
        asyncio.run(run)
    room = target.removeprefix("channel/")
    assert log == [("busy", "pixa", room), "run", ("idle", "pixa", room)] + (["rollback"] + posts if posts else [])


def test_nothing_runs_without_an_active_configuration():
    log = []
    asyncio.run(_use_case(log, configured=False).run_hosted(_item(), "pixa"))
    assert log == []
