"""Hosted runs: which hosted agents run on an item, and the frame around each run.

A hosted agent is one this server runs itself (a cloud agent configuration).
Each runner posts its own answer; this module decides which agents run, marks
the agent "working" in the item's room while its runner runs, records the runs
the far side takes so a restart can pick them up, and posts what a failed or
cancelled run leaves in the room.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any, Protocol

from app.business.agent_lifecycle import Workspaces
from app.business.conversations import UnitOfWork
from app.business.direct_messages import NO_RESPONSE
from app.business.room_names import is_assistant_room

logger = logging.getLogger(__name__)

# A run with a note target of these providers says so in the note when it is cancelled.
NOTE_CANCEL_PROVIDERS = ("hermes", "changbot")
CLAIM_AT_ONCE = 10
CANCELLED_TEXT = "The run was cancelled"


@dataclass(frozen=True)
class HostedLimits:
    """The hosted-run depth limit and the coordinated handoff limits, from the configuration."""
    max_depth: int
    handoffs: bool
    max_handoffs: int


@dataclass(frozen=True)
class HostedItem:
    """The item a hosted agent runs on: its Workspace, the trigger as the runners receive it, and its depth."""
    workspace: str
    trigger: dict
    depth: int

    @property
    def id(self) -> str | None:
        return self.trigger.get("id")

    @property
    def target(self) -> str:
        return self.trigger.get("target") or ""

    @property
    def source(self) -> str | None:
        return self.trigger.get("source")

    @property
    def is_reaction(self) -> bool:
        return isinstance((self.trigger.get("metadata") or {}).get("reaction"), dict)

    @property
    def on_note(self) -> bool:
        return self.target.startswith("channel/") and is_assistant_room(self.target.removeprefix("channel/"))


@dataclass(frozen=True)
class HostedConfig:
    """An active hosted configuration; `runtime` is what the runner adapter runs, opaque here."""
    agent: str
    provider: str
    model: str
    runtime: Any


@dataclass(frozen=True)
class RunRecord:
    """A run the far side took: kept so another server can pick it up after a restart."""
    trigger_id: str
    workspace: str
    agent: str
    run_id: str
    trigger: dict
    depth: int


@dataclass(frozen=True)
class Completed:
    """The runner posted its answer, or chose to post nothing."""


@dataclass(frozen=True)
class Failed:
    """The run failed; `as_is` when the far side worded the text for the room."""
    text: str
    as_is: bool


@dataclass(frozen=True)
class Cancelled:
    pass


@dataclass(frozen=True)
class NotPollable:
    """A picked-up run of a provider whose runs are not recorded."""


RunOutcome = Completed | Failed | Cancelled | NotPollable


class HostedConfigs(Protocol):
    def active(self, agent_names: Iterable[str]) -> dict[str, HostedConfig]:
        """The active hosted configurations among these agents, in the bound Workspace."""
        ...


class HostedRunners(Protocol):
    async def run(self, config: HostedConfig, item: HostedItem,
                  on_started: Callable[[str], Awaitable[None]], on_finished: Callable[[], None]) -> RunOutcome:
        """Run the provider the config names and post its answer through the hosted reply path.

        Calls `on_started` with the run id when the far side takes the run, and `on_finished`
        when the run ends, before the answer is posted.
        """
        ...

    async def poll(self, config: HostedConfig, record: RunRecord) -> RunOutcome:
        """Follow a picked-up run to its end and post its answer or the interrupted line."""
        ...


class HostedPresence(Protocol):
    def mark(self, agent: str, room: str, busy: bool) -> None:
        """The room in or out of the agent's busy rooms, in its own unit of work; never raises."""
        ...

    def clear(self) -> None:
        """Every hosted agent idle with no busy room, in every Workspace."""
        ...


class RunRecords(Protocol):
    async def started(self, record: RunRecord) -> None:
        """Record the run and keep it fresh while its holder runs it, until `finished`."""
        ...

    def finished(self, record: RunRecord) -> None:
        """Remove the run's record, whoever holds it."""
        ...

    def claim_stale(self, limit: int) -> list[RunRecord]:
        """Take stale records, oldest first, skipping those another worker holds."""
        ...


class HostedErrors(Protocol):
    async def post(self, item: HostedItem, agent: str, text: str) -> None:
        """Post an error line where the item was, in its own unit of work; a failure is logged only."""
        ...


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
    """The agents to run on an item, in order, each once."""
    if not targets or targets == [NO_RESPONSE]:
        return []
    if depth >= limits.max_depth and not coordinated_handoff(handoff, limits):
        logger.warning("cloud_agent: max depth %d reached, skipping", depth)
        return []
    return list(dict.fromkeys(name for name in targets if name != NO_RESPONSE))


def failure_text(failed: Failed, config: HostedConfig) -> str:
    if failed.as_is:
        return failed.text[:500]
    detail = failed.text[:200] if failed.text else "Unknown error"
    return f"Failed to get a response from {config.provider}/{config.model}: {detail}"


class HostedRuns:
    def __init__(self, work: UnitOfWork, configs: HostedConfigs, runners: HostedRunners, presence: HostedPresence,
                 records: RunRecords, errors: HostedErrors, workspaces: Workspaces,
                 submit: Callable[[RunRecord], None]):
        self.work = work
        self.configs = configs
        self.runners = runners
        self.presence = presence
        self.records = records
        self.errors = errors
        self.workspaces = workspaces
        self.submit = submit

    async def run_hosted(self, item: HostedItem, agent: str) -> None:
        config = self.configs.active([agent]).get(agent)
        if config is None:
            return
        room = self.workspaces.resolve_busy_room(item.target.removeprefix("channel/"), agent)
        record = RunRecord(item.id or "", item.workspace, agent, "", item.trigger, item.depth)

        async def on_started(run_id: str) -> None:
            if item.id and run_id:
                await self.records.started(replace(record, run_id=str(run_id)))

        def on_finished() -> None:
            if item.id:
                self.records.finished(record)

        self._mark(agent, room, True)
        try:
            outcome = await self.runners.run(config, item, on_started, on_finished)
        finally:
            self._mark(agent, room, False)
        if isinstance(outcome, Cancelled):
            if item.on_note and config.provider in NOTE_CANCEL_PROVIDERS:
                self.work.rollback()
                await self.errors.post(item, agent, CANCELLED_TEXT)
            raise asyncio.CancelledError
        if isinstance(outcome, Failed) and not item.is_reaction:
            # A reaction is feedback that a bot may leave unanswered.
            self.work.rollback()
            await self.errors.post(item, agent, failure_text(outcome, config))

    def resume_runs(self) -> None:
        for record in self.records.claim_stale(CLAIM_AT_ONCE):
            self.submit(record)

    async def resume_run(self, record: RunRecord) -> None:
        try:
            config = self.configs.active([record.agent]).get(record.agent)
            if config is None:
                return
            await self.records.started(record)
            await self.runners.poll(config, record)
        finally:
            self.records.finished(record)

    def clear_hosted_presence(self) -> None:
        self.presence.clear()

    def _mark(self, agent: str, room: str | None, busy: bool) -> None:
        if room:
            self.presence.mark(agent, room, busy)
