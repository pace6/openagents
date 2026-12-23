"""A run of a hosted agent on an item: what it runs on, its configuration, its record and how it ended.

A hosted agent is one this server runs itself (a cloud agent configuration).
"""

from dataclasses import dataclass
from typing import Any

from app.business.room_names import is_assistant_room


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
class Unconfirmed:
    """A bot was sent the message and did not confirm it in time."""


@dataclass(frozen=True)
class NoAnswer:
    """An AI model did not answer in time."""


@dataclass(frozen=True)
class Cancelled:
    pass


@dataclass(frozen=True)
class NotPollable:
    """A picked-up run of a provider whose runs are not recorded."""


RunOutcome = Completed | Failed | Unconfirmed | NoAnswer | Cancelled | NotPollable
