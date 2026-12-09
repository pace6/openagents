"""Today's hosted runners and error post behind business/hosted_runs.py."""

import asyncio
import logging

from app.business.hosted_runs import Cancelled, Completed, Failed, NotPollable
from app.infrastructure.postgres.conversations import _scope_state

logger = logging.getLogger(__name__)


class CloudRunners:
    async def run(self, config, item, on_started, on_finished):
        from app.services import cloud_agent
        from app.services.hermes_agent import AgentRunError, RunHooks

        db = _scope_state.get().store.db
        try:
            await cloud_agent._invoke_single(db, item.workspace, item.trigger, config.runtime, item.depth,
                                             hooks=RunHooks(on_started, on_finished))
        except asyncio.CancelledError:
            return Cancelled()
        except Exception as exc:
            logger.exception("cloud_agent: failed to invoke %s (%s/%s)", config.agent, config.provider, config.model)
            return Failed(str(exc), isinstance(exc, AgentRunError))
        return Completed()

    async def poll(self, config, record):
        from app.services import hermes_agent

        target = hermes_agent.target_for(config.runtime)
        if target is None:
            return NotPollable()
        await hermes_agent.follow_picked_up(_scope_state.get().store.db, config.runtime, target, record)
        return Completed()


class CloudErrors:
    async def post(self, item, agent, text):
        from app.services import cloud_agent

        await cloud_agent._post_error_message(item.workspace, item.trigger, agent, text)
