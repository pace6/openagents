"""Entry points of hosted runs (business/hosted_runs.py): the dispatcher's per-target
unit of work, the scheduler's resume pass, its worker, and the startup clear."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager

from app.business.hosted_runs import HostedItem, HostedLimits, HostedRuns, RunRecord, hosted_targets
from app.config import config
from app.database import SessionLocal

logger = logging.getLogger(__name__)

_binding: tuple[HostedRuns, Callable[..., AbstractContextManager]]


def bind_hosted_runs(operations: HostedRuns, open_scope) -> None:
    global _binding
    _binding = operations, open_scope


def limits() -> HostedLimits:
    return HostedLimits(config.CLOUD_AGENT_MAX_DEPTH, config.COMPLETION_ROUTING_ENABLED,
                        config.COMPLETION_ROUTING_MAX_HANDOFFS)


def targets_of(event_data: dict) -> tuple[list[str], int]:
    """The agents to run on this trigger, and its depth."""
    metadata = event_data.get("metadata") or {}
    depth = metadata.get("cloud_agent_depth", 0)
    agents = hosted_targets(metadata.get("target_agents") or [], depth, metadata.get("orchestration"), limits())
    return agents, depth


async def run_target(db, workspace_id, event_data: dict, agent_name: str, depth: int) -> None:
    """One target's run, in a unit of work on its own session, bound to the item's Workspace."""
    operations, open_scope = _binding
    with open_scope(db, workspace_id):
        await operations.run_hosted(HostedItem(workspace_id, event_data, depth), agent_name)


def resume_runs() -> None:
    """The scheduler's pass: claimed runs go to the hosted workers."""
    _binding[0].resume_runs()


def submit_resume(record: RunRecord) -> None:
    from app.services.cloud_agent import _cloud_executor

    _cloud_executor.submit(resume_in_worker, record)


def resume_in_worker(record: RunRecord) -> None:
    """Worker entry: follow one claimed run to its end, in its Workspace."""
    operations, open_scope = _binding
    db = SessionLocal()
    try:
        with open_scope(db, record.workspace):
            asyncio.run(operations.resume_run(record))
    except Exception:
        logger.exception("run_ledger: resuming %s failed", record.trigger_id)
    finally:
        db.close()


def clear_presence() -> None:
    _binding[0].clear_hosted_presence()
