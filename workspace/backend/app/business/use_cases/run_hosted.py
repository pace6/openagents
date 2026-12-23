"""A bot that the Workspace runs works on a message."""

import asyncio
from dataclasses import replace

from app.business.agent_lifecycle import Workspaces
from app.business.conversations import UnitOfWork
from app.business.driven_ports import HostedErrors, HostedRunners
from app.business.hosted_run import (
    Cancelled, Completed, Failed, HostedConfig, HostedItem, NoAnswer, RunOutcome, RunRecord, Unconfirmed,
)
from app.business.hosted_runs import HostedConfigs, HostedPresence, RunRecords

# A run with a note target of these providers says so in the note when it is cancelled.
NOTE_CANCEL_PROVIDERS = ("hermes", "changbot")
CANCELLED_TEXT = "The run was cancelled"
UNCONFIRMED_TEXT = "The bot received the message but hasn't confirmed it yet."
NO_ANSWER_TEXT = "The AI model didn't answer in time."


class RunHosted:
    def __init__(self, work: UnitOfWork, configs: HostedConfigs, runners: HostedRunners, presence: HostedPresence,
                 records: RunRecords, errors: HostedErrors, workspaces: Workspaces) -> None:
        self.work = work
        self.configs = configs
        self.runners = runners
        self.presence = presence
        self.records = records
        self.errors = errors
        self.workspaces = workspaces

    async def run_hosted(self, item: HostedItem, agent: str) -> None:
        """Runs one hosted agent on an item. The dispatcher (app/services/cloud_agent.py) starts an item's
        targets concurrently, each in its own unit of work bound to the item's Workspace, and calls this for
        each. An agent with no active hosted configuration runs nothing. The runner posts its own answer
        through the hosted reply path; this posts only what a run that did not complete leaves in the room.
        """
        config = self.find_config(agent)
        if config is None:
            return
        outcome = await self.run_bot(config, item)
        if not isinstance(outcome, Completed):
            await self.report_failure(outcome, config, item)

    def find_config(self, agent: str) -> HostedConfig | None:
        return self.configs.active([agent]).get(agent)

    async def run_bot(self, config: HostedConfig, item: HostedItem) -> RunOutcome:
        """The agent is working in the item's room only while its runner runs. A run the far side took is
        recorded from its start until it ends, before its answer is posted."""
        room = self.workspaces.resolve_busy_room(item.target.removeprefix("channel/"), config.agent)
        record = RunRecord(item.id or "", item.workspace, config.agent, "", item.trigger, item.depth)

        async def on_started(run_id: str) -> None:
            if item.id and run_id:
                await self.records.started(replace(record, run_id=str(run_id)))

        def on_finished() -> None:
            if item.id:
                self.records.finished(record)

        if room:
            self.presence.mark(config.agent, room, True)
        try:
            return await self.runners.run(config, item, on_started, on_finished)
        finally:
            if room:
                self.presence.mark(config.agent, room, False)

    async def report_failure(self, outcome: RunOutcome, config: HostedConfig, item: HostedItem) -> None:
        """Posts one line where the item was, after the unit of work is rolled back. A reaction gets nothing,
        since a bot may leave it unanswered. A cancelled run posts only for an assistant-note target of
        Hermes or Pixel Bot, then the cancellation goes on."""
        match outcome:
            case Cancelled():
                if item.on_note and config.provider in NOTE_CANCEL_PROVIDERS:
                    self.work.rollback()
                    await self.errors.post(item, config.agent, CANCELLED_TEXT)
                raise asyncio.CancelledError
            case _ if item.is_reaction:
                return
            case Failed():
                self.work.rollback()
                await self.errors.post(item, config.agent, describe_failure(outcome, config))
            case Unconfirmed():
                self.work.rollback()
                await self.errors.post_unconfirmed(item, config.agent, UNCONFIRMED_TEXT)
            case NoAnswer():
                self.work.rollback()
                await self.errors.post(item, config.agent, NO_ANSWER_TEXT)


def describe_failure(failed: Failed, config: HostedConfig) -> str:
    if failed.as_is:
        return failed.text[:500]
    detail = failed.text[:200] if failed.text else "Unknown error"
    return f"Failed to get a response from {config.provider}/{config.model}: {detail}"
