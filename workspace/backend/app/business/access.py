"""Access facts that operations in other modules can ask for."""

from dataclasses import dataclass, field, replace
from typing import Protocol

from app.business.conversations import Message


class WorkspaceRef(Protocol):
    id: str


@dataclass(frozen=True)
class WorkspaceCollaboratorAccess:
    email: str
    role: str | None


@dataclass(frozen=True)
class WorkspaceAccessSnapshot:
    id: str
    status: str | None
    password_hash: str | None = field(repr=False)
    require_login: bool
    legacy_machine_access: bool
    creator_email: str | None
    collaborators: tuple[WorkspaceCollaboratorAccess, ...]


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


@dataclass(frozen=True)
class SharedMessageCredential:
    pass


@dataclass(frozen=True)
class ScopedMessageCredential:
    agent: str
    room: str


MessageCredential = SharedMessageCredential | ScopedMessageCredential


class SharedEventAccess(Protocol):
    def event_write_allowed(self, workspace: WorkspaceRef) -> bool: ...

    def message_credential(self, workspace: WorkspaceRef) -> MessageCredential | None: ...


def authorized_message(message: Message, credential: MessageCredential | None) -> Message | None:
    if isinstance(credential, SharedMessageCredential):
        return message
    if (credential is None or message.source != f"openagents:{credential.agent}"
            or message.type != "workspace.message.posted" or message.target != f"channel/{credential.room}"
            or message.visibility == "direct"):
        return None
    payload, metadata = scoped_post_fields(message.payload, message.metadata)
    return replace(message, payload=payload, metadata=metadata)


def scoped_post_fields(payload: dict | None, metadata: dict | None) -> tuple[dict, dict]:
    safe_metadata = {"agent_mode", "stop_notice", "status_kind", "model", "todos", "session_id", "client_key"}
    metadata = {key: value for key, value in (metadata or {}).items() if key in safe_metadata}
    metadata["target_agents"] = ["__no_response__"]
    drop = {"attachments", "acting_for", "mentions", "target_agents", "sender_email", "requester_email"}
    payload = {key: value for key, value in (payload or {}).items() if key not in drop}
    return payload, metadata


class LockedDecisionAccess(WorkspaceAccess, Protocol):
    def decision_actor(self, workspace: WorkspaceRef, caller: ApprovalCaller) -> DecisionActor | None: ...
