"""Decisions for reactions to conversation messages."""

from enum import Enum, auto


class ReactionChange(Enum):
    KEEP = auto()
    ADD = auto()
    REMOVE = auto()


def plan_reaction(active: bool, exists: bool) -> ReactionChange:
    if active == exists:
        return ReactionChange.KEEP
    return ReactionChange.ADD if active else ReactionChange.REMOVE


def wakes_reaction_author(source: str) -> bool:
    """A new reaction can wake only a bot author."""
    return source.startswith("openagents:")
