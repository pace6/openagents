"""Entry points of hosted runs (business/hosted_runs.py) for the scheduler and startup.

The dispatcher that runs an item's targets, and the worker that follows a
picked-up run, stay with the hosted runtime (services/cloud_agent.py).
"""

from app.business.hosted_runs import HostedRuns

_operations: HostedRuns


def bind_hosted_runs(operations: HostedRuns) -> None:
    global _operations
    _operations = operations


def resume_runs() -> None:
    """The scheduler's pass: claimed runs go to the hosted workers."""
    _operations.resume_runs()


def clear_presence() -> None:
    """At startup: no run of a hosted agent survives a restart."""
    _operations.clear_hosted_presence()
