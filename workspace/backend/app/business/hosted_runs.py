"""Hosted runs: which hosted agents run on an item, and picking up runs a stopped server left.

Running one of them on an item is the use case app/business/use_cases/run_hosted.py.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from app.business.direct_messages import NO_RESPONSE
from app.business.driven_ports import HostedRunners
from app.business.hosted_run import HostedConfig, RunRecord

logger = logging.getLogger(__name__)

CLAIM_AT_ONCE = 10


@dataclass(frozen=True)
class HostedLimits:
    """The hosted-run depth limit and the coordinated handoff limits, from the configuration."""
    max_depth: int
    handoffs: bool
    max_handoffs: int


class HostedConfigs(Protocol):
    # [DRIVEN-PORT]: HostedConfigs.active(agent_names)
    def active(self, agent_names: Iterable[str]) -> dict[str, HostedConfig]:
        """Concept: a hosted agent's runtime configuration.
        Contract: returns the active hosted configurations among these agents, in the bound Workspace, each
        with its provider and model, by agent name.
        Not guaranteed: that a configuration stays active after the read.
        """


class HostedPresence(Protocol):
    # [DRIVEN-PORT]: HostedPresence.mark(agent, room, busy)
    def mark(self, agent: str, room: str, busy: bool) -> None:
        """Concept: a hosted agent working in a room.
        Contract: puts the room in or out of the agent's busy rooms, under the agent's row lock and in its
        own unit of work: a busy room moves to the end of the busy rooms (at most 50), an idle one is
        dropped, and the agent is working while any room is busy, otherwise idle. It never raises.
        Not guaranteed: that the presence is saved or seen by a subscriber.
        """

    # [DRIVEN-PORT]: HostedPresence.clear()
    def clear(self) -> None:
        """Concept: a hosted agent working in a room.
        Contract: sets every hosted agent idle with no busy room, in every Workspace, in its own unit of
        work. A failure is logged, not raised.
        """


class RunRecords(Protocol):
    # [DRIVEN-PORT]: RunRecords.started(record)
    async def started(self, record: RunRecord) -> None:
        """Concept: a run the far side took, kept so another server can pick it up.
        Contract: records the run (trigger, run id, agent, depth) with this process as its holder, in its
        own unit of work, and keeps it fresh while its holder runs it, until `finished`. A failure to
        record is logged, not raised.
        Not guaranteed: two agents running on one trigger share one record.
        """

    # [DRIVEN-PORT]: RunRecords.finished(record)
    def finished(self, record: RunRecord) -> None:
        """Concept: a run the far side took, kept so another server can pick it up.
        Contract: removes the run's record, whoever holds it, in its own unit of work, and stops keeping it
        fresh. A failure is not raised.
        """

    # [DRIVEN-PORT]: RunRecords.claim_stale(limit)
    def claim_stale(self, limit: int) -> list[RunRecord]:
        """Concept: a run the far side took, kept so another server can pick it up.
        Contract: takes stale records, oldest first and at most `limit`, skipping those another worker
        holds, and makes this process their holder, in its own unit of work. It returns none when the
        claim fails.
        Not guaranteed: that a stopped holder's record is claimed by exactly the next pass.
        """


def coordinated_handoff(handoff, limits: HostedLimits) -> bool:
    """A bounded server handoff to the next step of a coordinated request."""
    handoff = handoff or {}
    if not isinstance(handoff, dict):
        return False
    step = handoff.get("step")
    return (limits.handoffs and handoff.get("action") == "next"
            and bool(handoff.get("root_id")) and type(step) is int
            and 1 <= step <= limits.max_handoffs)


def hosted_targets(targets, depth: int, handoff, limits: HostedLimits) -> list[str]:
    """The hosted agents to run on an item, in order, each once. A hosted agent is one this server runs.
    It returns none for an item with no target agents or with only the no-response target, and none past
    the depth limit unless the item is a bounded coordinated handoff; otherwise it drops the no-response
    target and repeated names. The dispatcher (app/services/cloud_agent.py) calls it.
    """
    if not targets or targets == [NO_RESPONSE]:
        return []
    if depth >= limits.max_depth and not coordinated_handoff(handoff, limits):
        logger.warning("cloud_agent: max depth %d reached, skipping", depth)
        return []
    return list(dict.fromkeys(name for name in targets if name != NO_RESPONSE))


class HostedRuns:
    def __init__(self, configs: HostedConfigs, runners: HostedRunners, presence: HostedPresence, records: RunRecords,
                 submit: Callable[[RunRecord], None]) -> None:
        self.configs = configs
        self.runners = runners
        self.presence = presence
        self.records = records
        self.submit = submit

    def resume_runs(self) -> None:
        """Claims at most 10 stale run records, the runs a stopped server was following, and hands each to
        a worker. Boundary (app/boundary/hosted_runs.py) calls it from the scheduler, every third cycle.
        """
        for record in self.records.claim_stale(CLAIM_AT_ONCE):
            self.submit(record)

    async def resume_run(self, record: RunRecord) -> None:
        """Finishes a claimed record with no active configuration; otherwise keeps the record fresh while
        the runner polls the run, and finishes it however the poll ends. A worker
        (app/services/cloud_agent.py) calls it.
        """
        try:
            config = self.configs.active([record.agent]).get(record.agent)
            if config is None:
                return
            await self.records.started(record)
            await self.runners.poll(config, record)
        finally:
            self.records.finished(record)

    def clear_hosted_presence(self) -> None:
        """Ends every room's hosted-agent busy mark a stopped server left. Boundary
        (app/boundary/hosted_runs.py) calls it at startup.
        """
        self.presence.clear()
