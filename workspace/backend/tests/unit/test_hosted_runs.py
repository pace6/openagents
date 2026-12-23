"""Hosted runs: which agents run on an item, and picking up runs a stopped server left (business/hosted_runs.py)."""

import asyncio

import pytest

from app.business.hosted_run import Completed, HostedConfig, NotPollable, RunRecord
from app.business.hosted_runs import HostedLimits, HostedRuns, hosted_targets
from tests.fakes.hosted_runs import Configs, Presence, Records, Runners

LIMITS = HostedLimits(max_depth=3, handoffs=True, max_handoffs=6)


def _runs(log, outcome=Completed(), stale=(), configured=True):
    configs = {"pixa": HostedConfig("pixa", "openai", "m-1", object())} if configured else {}
    return HostedRuns(Configs(configs), Runners(log, outcome), Presence(log), Records(log, stale),
                      lambda record: log.append(("submit", record.trigger_id)))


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


def test_clearing_hosted_presence_clears_every_hosted_agent():
    log = []
    _runs(log).clear_hosted_presence()
    assert log == ["clear"]


def test_each_claimed_run_is_handed_to_a_worker():
    log = []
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
    log = []
    record = RunRecord("e1", "ws", "pixa", "r1", {"id": "e1"}, 0)
    run = _runs(log, outcome, configured=configured).resume_run(record)
    if isinstance(outcome, Exception):
        with pytest.raises(RuntimeError):
            asyncio.run(run)
    else:
        asyncio.run(run)
    assert [entry if entry != ("started", record) else "started" for entry in log] == expected
