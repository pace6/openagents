"""Clients of the Workspace's own API that act as a person: Yumi's tools and Erawan Builder's door.

Both call the Workspace API in process as that person, so each request keeps the
rules of the route it calls. What is theirs alone is here: who the acting person
is, and which coding-worker lines Erawan Builder's door sends on as progress.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

PROGRESS = "ความคืบหน้า:"
POSTED = "workspace.message.posted"


@dataclass(frozen=True)
class ActingPerson:
    """The person a client acts for, as the short Workspace session names them."""
    email: str
    firebase_uid: str | None
    display_name: str | None
    email_verified_at: object | None


class ActingPeople(Protocol):
    def person(self, email: str) -> ActingPerson | None: ...


@dataclass(frozen=True)
class BuilderProgressLine:
    """A coding worker's progress in a job's room, without the progress prefix."""
    channel: str
    agent: str
    text: str


class BuilderProgress(Protocol):
    def send(self, url: str, key: str, progress: BuilderProgressLine) -> None: ...


class BuilderProgressPort(Protocol):
    def forward_builder_progress(self, workspace_id: str, message: Mapping, *, url: str, key: str,
                                 builder_workspace: Callable[[], str]) -> BuilderProgressLine | None: ...


class BuilderProgressForwarding:
    def __init__(self, progress: BuilderProgress):
        self.progress = progress

    def forward_builder_progress(self, workspace_id: str, message: Mapping, *, url: str, key: str,
                                 builder_workspace: Callable[[], str]) -> BuilderProgressLine | None:
        """Send an agent's status line that starts with the progress prefix, in a room of the
        builder's Workspace, to Erawan's control plane. The builder's Workspace is read only
        for such a line. Returns the line sent, or None."""
        payload = message.get("payload") or {}
        source, target = message.get("source") or "", message.get("target") or ""
        content = str(payload.get("content") or "").strip()
        if (not url or not key or message.get("type") != POSTED or payload.get("message_type") != "status"
                or not source.startswith("openagents:") or not target.startswith("channel/")
                or not content.startswith(PROGRESS)):
            return None
        if str(builder_workspace()) != str(workspace_id):
            return None
        line = BuilderProgressLine(channel=target, agent=source[len("openagents:"):],
                                   text=content[len(PROGRESS):].strip()[:200])
        self.progress.send(url, key, line)
        return line
