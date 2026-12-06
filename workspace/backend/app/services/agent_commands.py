"""Bound entries available to the parent operations and legacy routing callers."""

from collections.abc import Callable


_stage: Callable
_stopped: Callable


def bind_agent_commands(stage: Callable, stopped: Callable) -> None:
    global _stage, _stopped
    _stage = stage
    _stopped = stopped


def stage_agent_command(db, workspace, agent, action, payload):
    _stage(db, str(workspace.id), agent, action, payload)


def agent_work_stopped(db, workspace, room):
    return _stopped(db, str(workspace.id), room)
