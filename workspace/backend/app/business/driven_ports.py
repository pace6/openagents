"""Driven ports of Business Logic. Those of the other modules are still beside their operations."""

from collections.abc import Awaitable, Callable
from typing import Protocol

from app.business.hosted_run import HostedConfig, HostedItem, RunOutcome, RunRecord


class HostedRunners(Protocol):
    # [DRIVEN-PORT]: HostedRunners.run(config, item, on_started, on_finished)
    async def run(self, config: HostedConfig, item: HostedItem,
                  on_started: Callable[[str], Awaitable[None]], on_finished: Callable[[], None]) -> RunOutcome:
        """Concept: a run of a hosted agent.
        Contract: runs the provider the config names and posts its answer through the hosted reply path.
        It calls `on_started` with the run id when the far side takes the run, and `on_finished` when the
        run ends, before the answer is posted. It hands a message over again only when the far side cannot
        have taken it. It returns completed (an answer posted, or nothing to post), failed (with its text,
        marked when the far side worded it for the room), unconfirmed when a bot was sent the message and did
        not confirm it in time, no answer when an AI model did not answer in time, or cancelled; it does not
        raise for a failed run.
        Not guaranteed: that the far side keeps a run it took; that a bot woken by a wake answers; that a bot
        whose run ended unconfirmed did not take the message.
        """

    # [DRIVEN-PORT]: HostedRunners.poll(config, record)
    async def poll(self, config: HostedConfig, record: RunRecord) -> RunOutcome:
        """Concept: a run of a hosted agent.
        Contract: follows a picked-up run to its end and posts its answer or the interrupted line. It
        returns completed, or not pollable for a provider whose runs are not recorded.
        Not guaranteed: that the far side kept the run.
        """


class HostedErrors(Protocol):
    # [DRIVEN-PORT]: HostedErrors.post(item, agent, text)
    async def post(self, item: HostedItem, agent: str, text: str) -> None:
        """Concept: an error line where the item was.
        Contract: posts an error line as the agent where the item was, in its own unit of work; a failure
        is logged only.
        Not guaranteed: that the post is accepted.
        """

    # [DRIVEN-PORT]: HostedErrors.post_unconfirmed(item, agent, text)
    async def post_unconfirmed(self, item: HostedItem, agent: str, text: str) -> None:
        """Concept: a line where the item was, for a message the agent has not confirmed.
        Contract: posts as `post` does, without "[Error]" before the text. The line has the status "failed",
        so notifications, watches and routines count it as an error. A later answer of the agent to the same
        item is still accepted.
        Not guaranteed: that the post is accepted.
        """
