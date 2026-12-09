"""Hosted runs: which agents run on an item, and the frame around each run (business/hosted_runs.py)."""

import asyncio

import pytest

from app.business.hosted_runs import (
    Cancelled, Completed, Failed, HostedConfig, HostedItem, HostedLimits, HostedRuns, NotPollable, RunRecord,
    hosted_targets,
)
from app.business.room_names import ASSISTANT_ROOM_PREFIX

NOTE = f"channel/{ASSISTANT_ROOM_PREFIX}abc"
LIMITS = HostedLimits(max_depth=3, handoffs=True, max_handoffs=6)


class Log(list):
    pass


class Work:
    def __init__(self, log):
        self.log = log

    def rollback(self):
        self.log.append("rollback")


class Configs:
    def __init__(self, configs):
        self.configs = configs

    def active(self, agent_names):
        return {name: self.configs[name] for name in agent_names if name in self.configs}


class Runners:
    def __init__(self, log, outcome=Completed(), run_id=None):
        self.log, self.outcome, self.run_id = log, outcome, run_id

    async def run(self, config, item, on_started, on_finished):
        self.log.append("run")
        if self.run_id is not None:
            await on_started(self.run_id)
            on_finished()
        return self.outcome

    async def poll(self, config, record):
        self.log.append("poll")
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class Presence:
    def __init__(self, log):
        self.log = log

    def mark(self, agent, room, busy):
        self.log.append(("busy" if busy else "idle", agent, room))

    def clear(self):
        self.log.append("clear")


class Records:
    def __init__(self, log, stale=()):
        self.log, self.stale = log, list(stale)

    async def started(self, record):
        self.log.append(("started", record))

    def finished(self, record):
        self.log.append(("finished", record.trigger_id))

    def claim_stale(self, limit):
        self.log.append(("claim", limit))
        return self.stale


class Errors:
    def __init__(self, log):
        self.log = log

    async def post(self, item, agent, text):
        self.log.append(("post", agent, text))


class Workspaces:
    def resolve_busy_room(self, name, agent):
        return None if name == "gone" else name


def _runs(log, outcome=Completed(), provider="openai", run_id=None, stale=(), configured=True):
    configs = {"pixa": HostedConfig("pixa", provider, "m-1", object())} if configured else {}
    return HostedRuns(Work(log), Configs(configs), Runners(log, outcome, run_id), Presence(log), Records(log, stale),
                      Errors(log), Workspaces(), lambda record: log.append(("submit", record.trigger_id)))


def _item(target="channel/sales", reaction=False, trigger_id="e1"):
    metadata = {"reaction": {"message_id": "m"}} if reaction else {}
    trigger = {"target": target, "source": "human:a@b.test", "metadata": metadata}
    if trigger_id:
        trigger["id"] = trigger_id
    return HostedItem("ws", trigger, 0)


@pytest.mark.parametrize("targets, depth, handoff, limits, expected", [
    ([], 0, None, LIMITS, []),
    (["__no_response__"], 0, None, LIMITS, []),
    (["a", "__no_response__", "a", "b"], 0, None, LIMITS, ["a", "b"]),
    (["a"], 3, None, LIMITS, []),
    (["a"], 3, {"action": "next", "root_id": "root", "step": 4}, LIMITS, ["a"]),
    (["a"], 3, {}, LIMITS, []),
    (["a"], 3, {"action": "stop", "root_id": "root", "step": 2}, LIMITS, []),
    (["a"], 3, {"action": "next", "root_id": "root", "step": 7}, LIMITS, []),
    (["a"], 3, {"action": "next", "root_id": "root", "step": True}, LIMITS, []),
    (["a"], 3, {"action": "next", "root_id": "root", "step": 4}, HostedLimits(3, False, 6), []),
], ids=["none", "no-response", "each-once", "depth-limit", "handoff", "handoff-empty", "handoff-stop",
        "handoff-past-limit", "handoff-step-not-int", "handoffs-off"])
def test_hosted_targets_are_each_named_agent_once_within_the_depth_limit(targets, depth, handoff, limits, expected):
    assert hosted_targets(targets, depth, handoff, limits) == expected


@pytest.mark.parametrize("outcome, after", [
    (Completed(), []),
    (Failed("down", False), ["rollback", ("post", "pixa", "Failed to get a response from openai/m-1: down")]),
], ids=["completed", "failed"])
def test_the_agent_is_working_in_the_room_only_while_its_runner_runs(outcome, after):
    log = Log()
    asyncio.run(_runs(log, outcome).run_hosted(_item(), "pixa"))
    assert log == [("busy", "pixa", "sales"), "run", ("idle", "pixa", "sales")] + after


@pytest.mark.parametrize("trigger_id, target, recorded, room", [
    ("e1", "channel/sales", True, "sales"),
    (None, "channel/sales", False, "sales"),
    ("e1", "channel/gone", True, None),
], ids=["recorded", "no-trigger-id", "no-busy-room"])
def test_a_run_the_far_side_took_is_recorded_until_it_ends(trigger_id, target, recorded, room):
    log = Log()
    item = _item(target, trigger_id=trigger_id)
    asyncio.run(_runs(log, run_id="run-9").run_hosted(item, "pixa"))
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
    (Cancelled(), "hermes", NOTE, False, [("post", "pixa", "The run was cancelled")]),
    (Cancelled(), "changbot", NOTE, True, [("post", "pixa", "The run was cancelled")]),
    (Cancelled(), "openai", NOTE, False, []),
    (Cancelled(), "hermes", "channel/sales", False, []),
], ids=["failed-shown-as-is", "failed-framed", "failed-without-text", "failed-reaction",
        "cancelled-note-hermes", "cancelled-note-changbot", "cancelled-note-other", "cancelled-room"])
def test_a_failed_or_cancelled_run_posts_after_the_agent_is_idle(outcome, provider, target, reaction, posts):
    log = Log()
    runs = _runs(log, outcome, provider)
    run = runs.run_hosted(_item(target, reaction=reaction), "pixa")
    if isinstance(outcome, Cancelled):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run)
    else:
        asyncio.run(run)
    room = target.removeprefix("channel/")
    assert log == [("busy", "pixa", room), "run", ("idle", "pixa", room)] + (["rollback"] + posts if posts else [])


def test_nothing_runs_without_an_active_configuration():
    log = Log()
    asyncio.run(_runs(log, configured=False).run_hosted(_item(), "pixa"))
    assert log == []


def test_clearing_hosted_presence_clears_every_hosted_agent():
    log = Log()
    _runs(log).clear_hosted_presence()
    assert log == ["clear"]


def test_each_claimed_run_is_handed_to_a_worker():
    log = Log()
    stale = [RunRecord("e1", "ws", "pixa", "r1", {}, 0), RunRecord("e2", "ws", "pixa", "r2", {}, 0)]
    _runs(log, stale=stale).resume_runs()
    assert log == [("claim", 10), ("submit", "e1"), ("submit", "e2")]


@pytest.mark.parametrize("configured, outcome, expected", [
    (False, Completed(), [("finished", "e1")]),
    (True, NotPollable(), ["started", "poll", ("finished", "e1")]),
    (True, Completed(), ["started", "poll", ("finished", "e1")]),
    (True, RuntimeError("poll failed"), ["started", "poll", ("finished", "e1")]),
], ids=["no-configuration", "not-pollable", "completed", "raised"])
def test_a_picked_up_run_is_kept_fresh_while_polled_and_always_finished(configured, outcome, expected):
    log = Log()
    record = RunRecord("e1", "ws", "pixa", "r1", {"id": "e1"}, 0)
    run = _runs(log, outcome, configured=configured).resume_run(record)
    if isinstance(outcome, Exception):
        with pytest.raises(RuntimeError):
            asyncio.run(run)
    else:
        asyncio.run(run)
    assert [entry if entry != ("started", record) else "started" for entry in log] == expected
