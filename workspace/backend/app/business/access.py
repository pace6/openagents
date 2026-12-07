"""Access facts that operations in other modules can ask for."""

from dataclasses import dataclass
from typing import Protocol


class WorkspaceRef(Protocol):
    id: str


@dataclass(frozen=True)
class WorkspaceCredentials:
    workspace_credential: str | None
    authorization: str | None


@dataclass(frozen=True)
class ApprovalCaller:
    person: str | None
    authorization: str | None
    workspace_credential: str | None


@dataclass(frozen=True)
class DecisionActor:
    id: str
    label: str
    role: str | None


class WorkspaceAccess(Protocol):
    def allowed(self, workspace: WorkspaceRef, caller: WorkspaceCredentials, *,
                minimum_role: str | None = None) -> bool: ...


class WorkspaceRequestAccess(Protocol):
    def request_allowed(self, workspace: WorkspaceRef, caller: WorkspaceCredentials) -> bool: ...


class SharedEventAccess(Protocol):
    def event_write_allowed(self, workspace: WorkspaceRef) -> bool: ...


class LockedDecisionAccess(WorkspaceAccess, Protocol):
    def decision_actor(self, workspace: WorkspaceRef, caller: ApprovalCaller) -> DecisionActor | None: ...
