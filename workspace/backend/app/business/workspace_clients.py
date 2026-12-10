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
    def person(self, email: str) -> ActingPerson | None:
        """The person a client acts for, by email, or None. Infrastructure implements it and the assistant
        client in app/services calls it; Business Logic does not.
        """


@dataclass(frozen=True)
class BuilderProgressLine:
    """A coding worker's progress in a job's room, without the progress prefix."""
    channel: str
    agent: str
    text: str


class BuilderProgress(Protocol):
    # [DRIVEN-PORT]: BuilderProgress.send(url, key, progress)
    def send(self, url: str, key: str, progress: BuilderProgressLine) -> None:
        """Concept: a coding worker's progress sent to Erawan's control plane.
        Contract: posts the line's room, agent and text to the address with the key as a bearer, waiting
        at most 5 seconds. A connection failure or timeout is raised; an error status from the control plane
        is not.
        Not guaranteed: that the control plane accepted the line.
        """


class BuilderProgressPort(Protocol):
    # [DRIVING-PORT]: BuilderProgressPort.forward_builder_progress(workspace_id, message, *, url, key, builder_workspace)
    def forward_builder_progress(self, workspace_id: str, message: Mapping, *, url: str, key: str,
                                 builder_workspace: Callable[[], str]) -> BuilderProgressLine | None:
        """Use case: G8.2.
        Concept: an Erawan website job's progress, followed on the customer's page.
        Contract: sends an agent's status line that starts with the progress prefix, in a room of the
        builder's Workspace, to Erawan's control plane, without the prefix and cut to 200 characters (a
        failed send is logged and dropped); returns the line
        sent, or None for any other message, a missing address or key, or another Workspace. The builder's
        Workspace is read only for such a line. Routers (app/routers/erawan_builder.py) call it.
        """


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
