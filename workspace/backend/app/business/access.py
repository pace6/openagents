"""Access facts that operations in other modules can ask for."""

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from enum import Enum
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


ROLE_RANK = {"guest": 0, "viewer": 1, "member": 2, "admin": 3, "owner": 4}


def role_at_least(role: str | None, minimum_role: str | None) -> bool:
    """An unspecified minimum accepts any recorded role."""
    if minimum_role is None:
        return role is not None
    return ROLE_RANK.get(role or "", -1) >= ROLE_RANK.get(minimum_role, 99)


class ConnectionTrust(Enum):
    MISSING = "missing"
    WORKSPACE = "workspace"
    ROOM = "room"


class WorkspaceCredentialFacts(Protocol):
    # [DRIVEN-PORT]: WorkspaceCredentialFacts.deleted()
    def deleted(self) -> bool:
        """Concept: the credentials a caller presents at the Workspace gate.
        Contract: reports whether the Workspace is deleted.
        """

    # [DRIVEN-PORT]: WorkspaceCredentialFacts.uses_authoritative_bearer()
    def uses_authoritative_bearer(self) -> bool:
        """Concept: the credentials a caller presents at the Workspace gate.
        Contract: reports whether the caller presented a bearer identity that does not repeat the machine token.
        """

    # [DRIVEN-PORT]: WorkspaceCredentialFacts.shared_token_matches()
    def shared_token_matches(self) -> bool:
        """Concept: the credentials a caller presents at the Workspace gate.
        Contract: reports whether the caller's token equals the Workspace's shared credential; a Workspace
        without a shared credential never matches.
        """

    # [DRIVEN-PORT]: WorkspaceCredentialFacts.signed_role()
    def signed_role(self) -> str | None:
        """Concept: the credentials a caller presents at the Workspace gate.
        Contract: returns the role in the Workspace of the person the bearer identity verifies, from a
        membership record or the legacy creator or collaborator match, or None. The answer can come from the
        permission cache, and a person with a role is noted as seen. It reads on the session the gate was
        given, or on the session the Workspace was loaded on; without a session it returns None. No lock.
        Not guaranteed: that the role is still valid after the read.
        """

    # [DRIVEN-PORT]: WorkspaceCredentialFacts.connection_trust()
    def connection_trust(self) -> ConnectionTrust:
        """Concept: the credentials a caller presents at the Workspace gate.
        Contract: looks the token up as a connection of this Workspace. It returns MISSING when there is no
        token, no session or no such connection, ROOM for a connection scoped to a room, and WORKSPACE
        otherwise. It reads on the session the gate was given, or on the session the Workspace was loaded
        on. No lock.
        Not guaranteed: that the connection is still valid after the read.
        """

    # [DRIVEN-PORT]: WorkspaceCredentialFacts.open_without_token()
    def open_without_token(self) -> bool:
        """Concept: the credentials a caller presents at the Workspace gate.
        Contract: reports whether the Workspace has no shared credential and does not require sign-in.
        """


def allows_workspace(facts: WorkspaceCredentialFacts, minimum_role: str | None) -> bool:
    """Evaluate the general Workspace gate, reading credential facts in order."""
    if facts.deleted():
        return False
    if facts.uses_authoritative_bearer():
        role = facts.signed_role()
        return role is not None and role_at_least(role, minimum_role)
    if facts.shared_token_matches():
        return True
    connection = facts.connection_trust()
    if connection is not ConnectionTrust.MISSING:
        return connection is ConnectionTrust.WORKSPACE
    role = facts.signed_role()
    if role is not None:
        return role_at_least(role, minimum_role)
    return facts.open_without_token()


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
    # [DRIVEN-PORT]: WorkspaceAccess.allowed(workspace, caller, *, minimum_role)
    def allowed(self, workspace: WorkspaceRef, caller: WorkspaceCredentials, *,
                minimum_role: str | None = None) -> bool:
        """Concept: access-owned Workspace facts.
        Contract: applies the Workspace credential and role rules (the Workspace gate) to the caller's
        credentials at the given minimum role, on the operation's session. No lock.
        Not guaranteed: permission for a specific approval.
        """


class WorkspaceRequestAccess(Protocol):
    # [DRIVEN-PORT]: WorkspaceRequestAccess.request_allowed(workspace, caller)
    def request_allowed(self, workspace: WorkspaceRef, caller: WorkspaceCredentials) -> bool:
        """Concept: request credentials.
        Contract: applies the Workspace gate to the caller's credentials with no minimum role, on the
        session the Workspace was loaded on. No lock.
        Not guaranteed: that the same credential is still valid at another stage.
        """


@dataclass(frozen=True)
class SharedMessageCredential:
    pass


@dataclass(frozen=True)
class ScopedMessageCredential:
    agent: str
    room: str


MessageCredential = SharedMessageCredential | ScopedMessageCredential


class SharedEventAccess(Protocol):
    # [DRIVEN-PORT]: SharedEventAccess.event_write_allowed(workspace)
    def event_write_allowed(self, workspace: WorkspaceRef) -> bool:
        """Concept: shared event credentials.
        Contract: applies the Workspace gate to the Workspace's own shared credential, with no bearer and the
        member minimum, on the Workspace the caller already loaded. The credential is read before each
        stage. No lock.
        Not guaranteed: that the same credential is still valid at another stage, or that Room accepts the
        event.
        """

    # [DRIVEN-PORT]: SharedEventAccess.message_credential(workspace)
    def message_credential(self, workspace: WorkspaceRef) -> MessageCredential | None:
        """Concept: shared event credentials.
        Contract: returns the shared credential when `event_write_allowed` accepts it; otherwise the agent
        and room of a live connection scoped to a room that holds that credential; otherwise None. Business
        Logic accepts a scoped message only from that agent in that room and removes the disallowed fields.
        Not guaranteed: that the same credential is still valid at another stage, or that Room accepts the
        event.
        """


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
    # [DRIVEN-PORT]: LockedDecisionAccess.decision_actor(workspace, caller)
    def decision_actor(self, workspace: WorkspaceRef, caller: ApprovalCaller) -> DecisionActor | None:
        """Concept: access-owned reviewer facts.
        Contract: reads the reviewer after the approval lock and pending check. For a signed-in person with a
        role in the Workspace it returns their email, label and role; it refreshes the profile on the same
        transaction and keeps the role cached at entry when the request session stays clean. For the shared
        Workspace credential on a Workspace that does not require sign-in it returns the actor "token" with
        the owner role. Otherwise None.
        Not guaranteed: a role refresh during a lock wait.
        """


@dataclass(frozen=True, slots=True)
class Explanation:
    allowed: bool
    reason: str
    text: str

    def as_dict(self) -> dict:
        return {"allowed": self.allowed, "reason": self.reason, "text": self.text}


class ResourceGrantFact(Protocol):
    grantee_kind: str
    grantee_id: str
    granted_by: str | None
    rights: list[str] | None


class GrantReads(Protocol):
    # [DRIVEN-PORT]: GrantReads.grants()
    def grants(self) -> Collection[ResourceGrantFact]:
        """Concept: the grants on one resource that reach one caller.
        Contract: returns the active grants on the resource in the Workspace (each a ResourceGrantFact) that
        name the caller, a group the caller is in or, for an agent, its owner or a group its owner is in. It
        reads on the session the access check runs on. No lock.
        Not guaranteed: that a grant is still in force after the read.
        """

    # [DRIVEN-PORT]: GrantReads.group_label(group)
    def group_label(self, group: str) -> str:
        """Concept: the grants on one resource that reach one caller.
        Contract: returns the group's name, or "a group" when the group is not found. It reads on the session
        the access check runs on. No lock.
        """


class OwnedResourceReads(GrantReads, Protocol):
    # [DRIVEN-PORT]: OwnedResourceReads.owns_resource()
    def owns_resource(self) -> bool:
        """Concept: ownership of one resource, for one caller.
        Contract: reports whether the caller owns the resource: a person owns what is recorded under their
        email, an agent what is recorded under its name, and a person also what is recorded under an agent
        whose owner they are. It reads on the session the access check runs on. No lock.
        Not guaranteed: that the ownership is the same after the read.
        """

    # [DRIVEN-PORT]: OwnedResourceReads.owner_access()
    def owner_access(self) -> tuple[str, Explanation] | None:
        """Concept: ownership of one resource, for one caller.
        Contract: for a caller that is an agent with a recorded owner, returns the owner's email and the
        explanation of the same right for the owner as a person with their current Workspace role. For any
        other caller it returns None. It reads on the session the access check runs on. No lock.
        Not guaranteed: that the owner's right is the same after the read.
        """


class AgentRights(OwnedResourceReads, Protocol):
    # [DRIVEN-PORT]: AgentRights.assistant()
    def assistant(self) -> bool | None:
        """Concept: agent and service access.
        Contract: returns None for an agent that is not the Workspace's built-in assistant. For the built-in
        assistant it reports whether the caller is a person who has that assistant as their own. It is read
        when the decision reaches it. No lock.
        Not guaranteed: that the permission stays current after the read.
        """

    # [DRIVEN-PORT]: AgentRights.shared_in_room()
    def shared_in_room(self) -> bool:
        """Concept: agent and service access.
        Contract: reports whether the agent is among those its owner shared with the people of a room the
        caller is in. It is read when the decision reaches it. No lock.
        Not guaranteed: that the agent can accept a new request, or that the permission stays current after
        the read.
        """


def grants_right(rights, right: str) -> bool:
    rights = rights or []
    return right in rights or (right == "read" and "act" in rights)


def _grant_explanation(facts: GrantReads, principal: str, right: str) -> Explanation | None:
    grants = facts.grants()
    direct = next((grant for grant in grants if grant.grantee_kind != "group" and grants_right(grant.rights, right)), None)
    if direct:
        if principal == "agent" and direct.grantee_kind == "human":
            return Explanation(True, "inherited_from_owner",
                               f"Your owner ({direct.grantee_id}) was granted access, and you inherit it.")
        return Explanation(True, "grant", f"You were granted access by {direct.granted_by or 'the owner'}.")
    group = next((grant for grant in grants if grant.grantee_kind == "group" and grants_right(grant.rights, right)), None)
    if group:
        name = facts.group_label(group.grantee_id)
        return Explanation(True, f"group:{name}", f"Granted to the group “{name}”, which includes you.")
    return None


def agent_service_right(facts: AgentRights, *, kind: str, principal: str, admin: bool,
                        visibility: str | None, right: str, workspace: bool, inherit: bool,
                        include_thread_sharing: bool) -> Explanation:
    if principal == "machine":
        return Explanation(True, "machine", "Machine credential without agent identity (legacy full access).")
    assistant = facts.assistant() if kind == "agent" else None
    if assistant is not None:
        return Explanation(assistant and right in ("read", "act"), "personal",
                           "Yumi is a personal assistant and cannot be shared.")
    if facts.owns_resource():
        return Explanation(True, "owner", "You own this.")
    if visibility == "public" and right in ("read", "act"):
        return Explanation(True, "public", "This is public to everyone in the workspace.")
    if workspace and (grant := _grant_explanation(facts, principal, right)):
        return grant
    if include_thread_sharing and kind == "agent" and right in ("read", "act") and workspace and facts.shared_in_room():
        return Explanation(True, "thread_sharing", "The owner shared this agent with the people in your thread.")
    if principal == "agent" and inherit:
        owner = facts.owner_access()
        if owner is not None:
            email, inherited = owner
            if inherited.allowed:
                return Explanation(True, "inherited_from_owner",
                                   f"Your owner ({email}) can access this ({inherited.reason}); you inherit it.")
    if admin and principal == "human":
        return Explanation(False, "admin_metadata", "Admins see only metadata of private things; the owner can share it.")
    return Explanation(False, "denied", "You do not have access to this.")


def normalized_email(email: str | None) -> str | None:
    return (email or "").strip().lower() or None


class Principal:
    """Resolved caller for access decisions.

    kind: "human" (signed-in person, or an anonymous visitor with email None),
          "agent" (machine credential + agent identity), "machine" (machine
          credential without identity — legacy full access).
    """

    __slots__ = ("kind", "email", "role", "agent_name", "owner_email", "workspace_id", "_group_ids")

    def __init__(self, kind: str, email: str | None = None, role: str | None = None,
                 agent_name: str | None = None, owner_email: str | None = None,
                 workspace_id: str | None = None):
        self.kind = kind
        self.email = normalized_email(email)
        self.role = role
        self.agent_name = agent_name
        self.owner_email = normalized_email(owner_email)
        self.workspace_id = str(workspace_id) if workspace_id else None
        self._group_ids: set[str] | None = None

    # -- compat with the M1 Viewer -----------------------------------------
    @property
    def machine(self) -> bool:
        return self.kind == "machine"

    @property
    def is_human(self) -> bool:
        """Compat: "subject to filtering" (not a legacy machine credential)."""
        return self.kind != "machine"

    @property
    def is_agent(self) -> bool:
        return self.kind == "agent"

    @property
    def is_admin(self) -> bool:
        return self.machine or role_at_least(self.role, "admin")

    @property
    def is_guest(self) -> bool:
        return self.kind == "human" and self.role == "guest"

    @property
    def label(self) -> str:
        if self.kind == "agent":
            return f"openagents:{self.agent_name}"
        if self.email:
            return f"human:{self.email}"
        return "machine" if self.machine else "anonymous"

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Principal({self.kind}, {self.email or self.agent_name})"


def legacy_collaborator_role(role: str | None) -> str:
    if not role or role == "editor":
        return "member"
    return "guest" if role == "guest" else "viewer"


def grantee_identities(principal: Principal) -> list[tuple[str, str]]:
    """Identity grants can apply to an agent directly or through its owner."""
    if principal.kind == "human" and principal.email:
        return [("human", principal.email)]
    if principal.kind == "agent":
        identities = [("agent", principal.agent_name)]
        if principal.owner_email:
            identities.append(("human", principal.owner_email))
        return identities
    return []


def owns_resource(principal: Principal, address: str | None, agent_owner: Callable[[str], str | None]) -> bool:
    if not address:
        return False
    if address.startswith("human:"):
        email = normalized_email(address.removeprefix("human:"))
        return bool(email and "@" in email and principal.kind == "human" and principal.email == email)
    if address.startswith("openagents:"):
        agent = address.removeprefix("openagents:")
        if principal.kind == "agent":
            return principal.agent_name == agent
        if principal.kind == "human" and principal.email:
            return normalized_email(agent_owner(agent)) == principal.email
    return False


class PersonalRoomProjection(Protocol):
    name: str
    owner_email: str | None


def hidden_personal_rooms(principal: Principal, rooms: Iterable[PersonalRoomProjection]) -> set[str]:
    """The legacy room list uses its own Personal visibility projection."""
    if principal.kind == "agent" and principal.agent_name == "yumi":
        return set()
    return {room.name for room in rooms
            if not (principal.kind == "human" and principal.email == normalized_email(room.owner_email))}


@dataclass(frozen=True, slots=True)
class NamedAgent:
    name: str
    owner_email: str | None


class ResourcePrincipalFacts(Protocol):
    # [DRIVEN-PORT]: ResourcePrincipalFacts.verified_email()
    def verified_email(self) -> str | None:
        """Concept: who a caller is, for a resource check.
        Contract: returns the email of the person the bearer identity verifies, or None. Resolving it can
        create or refresh that person's user record on the session.
        """

    # [DRIVEN-PORT]: ResourcePrincipalFacts.verified_role()
    def verified_role(self) -> str | None:
        """Concept: who a caller is, for a resource check.
        Contract: returns that person's role in the Workspace, or None when they have none or no Workspace
        was supplied.
        Not guaranteed: that the role is the same after the read.
        """

    # [DRIVEN-PORT]: ResourcePrincipalFacts.uses_authoritative_bearer()
    def uses_authoritative_bearer(self) -> bool:
        """Concept: who a caller is, for a resource check.
        Contract: reports whether the caller presented a bearer identity that does not repeat the machine token.
        """

    # [DRIVEN-PORT]: ResourcePrincipalFacts.has_machine_credential()
    def has_machine_credential(self) -> bool:
        """Concept: who a caller is, for a resource check.
        Contract: reports whether the caller's token is the Workspace's shared credential or the token of a
        connection of this Workspace that is not scoped to a room. When no Workspace was supplied, any token
        counts.
        """

    # [DRIVEN-PORT]: ResourcePrincipalFacts.legacy_machine()
    def legacy_machine(self) -> bool:
        """Concept: who a caller is, for a resource check.
        Contract: reports the Workspace's legacy machine access setting; False when no Workspace was supplied.
        """

    # [DRIVEN-PORT]: ResourcePrincipalFacts.open_without_token()
    def open_without_token(self) -> bool:
        """Concept: who a caller is, for a resource check.
        Contract: reports whether the Workspace has no shared credential and does not require sign-in; False
        when no Workspace was supplied.
        """

    # [DRIVEN-PORT]: ResourcePrincipalFacts.named_agent()
    def named_agent(self) -> NamedAgent | None:
        """Concept: who a caller is, for a resource check.
        Contract: returns the stored name and owner email (a NamedAgent) of the Workspace's agent that the
        call or the request names, whatever its status, or None when no agent is named or the Workspace has
        no such agent.
        Not guaranteed: that the agent's owner is the same after the read.
        """


def resource_principal(facts: ResourcePrincipalFacts, workspace_id: str | None) -> Principal:
    """Retain the resource reader's distinct treatment of legacy machines and named agents."""
    if email := facts.verified_email():
        return Principal("human", email=email, role=facts.verified_role(), workspace_id=workspace_id)
    if facts.uses_authoritative_bearer():
        return Principal("human", workspace_id=workspace_id)
    if facts.has_machine_credential():
        agent = facts.named_agent()
        if agent is None:
            return Principal("machine", workspace_id=workspace_id)
        if facts.legacy_machine() and not agent.owner_email:
            return Principal("machine", agent_name=agent.name, workspace_id=workspace_id)
        return Principal("agent", agent_name=agent.name, owner_email=agent.owner_email, workspace_id=workspace_id)
    if facts.legacy_machine() and facts.open_without_token():
        return Principal("machine", workspace_id=workspace_id)
    return Principal("human", workspace_id=workspace_id)


@dataclass(frozen=True, slots=True)
class ResourceRead:
    kind: str
    visibility: str | None
    attached_to_room: bool


@dataclass(frozen=True, slots=True)
class PersonalRoom:
    owner_email: str | None


class ResourceRights(AgentRights, Protocol):
    # [DRIVEN-PORT]: ResourceRights.personal_room()
    def personal_room(self) -> PersonalRoom | None:
        """Concept: access to one resource, for one caller.
        Contract: returns the room's owner (a PersonalRoom) when the resource is a personal Yumi room, a room
        with an owner whose only agent is the built-in assistant, and None otherwise. It reads on the session
        the access check runs on. No lock.
        Not guaranteed: that the room or its members are the same after the read.
        """

    # [DRIVEN-PORT]: ResourceRights.room_participant()
    def room_participant(self) -> bool:
        """Concept: access to one resource, for one caller.
        Contract: reports whether the caller is a member of the room: a person by email, an agent by name.
        It reads on the session the access check runs on. No lock.
        Not guaranteed: that the room's members are the same after the read.
        """

    # [DRIVEN-PORT]: ResourceRights.attached_room_access()
    def attached_room_access(self) -> Explanation | None:
        """Concept: access to one resource, for one caller.
        Contract: finds, by name in the Workspace, the room the resource is attached to and returns the
        explanation of the same right on that room for the caller, one level deeper. It returns None when
        that room no longer exists. No lock.
        Not guaranteed: that the right is the same after the read.
        """

    # [DRIVEN-PORT]: ResourceRights.builtin_assistant()
    def builtin_assistant(self) -> bool:
        """Concept: access to one resource, for one caller.
        Contract: reports whether the resource is the Workspace's built-in assistant. It reads on the session
        the access check runs on. No lock.
        """


def explain_resource(
    facts: ResourceRights, caller: Principal, resource: ResourceRead, right: str,
    *, workspace: bool, depth: int, include_thread_sharing: bool,
) -> Explanation:
    """Explain the point read in the order in which its evidence is used."""
    if resource.kind in ("agent", "service"):
        return agent_service_right(
            facts, kind=resource.kind, principal=caller.kind, admin=caller.is_admin, visibility=resource.visibility,
            right=right, workspace=workspace, inherit=depth == 0, include_thread_sharing=include_thread_sharing,
        )
    if caller.kind == "machine":
        return Explanation(True, "machine", "Machine credential without agent identity (legacy full access).")
    if resource.kind == "channel" and (room := facts.personal_room()) is not None:
        owner = (room.owner_email or "").strip().lower() or None
        own = caller.kind == "human" and caller.email == owner
        assistant = (caller.kind == "agent" and caller.agent_name == "yumi"
                     and bool(caller.owner_email) and caller.owner_email == owner)
        return Explanation(bool((own or assistant) and right in ("read", "act")), "personal",
                           "This is a personal Yumi conversation.")
    if facts.owns_resource():
        return Explanation(True, "owner", "You own this.")
    if resource.visibility == "public" and right in ("read", "act"):
        return Explanation(True, "public", "This is public to everyone in the workspace.")
    if resource.kind == "channel" and right in ("read", "act") and facts.room_participant():
        return Explanation(True, "participant", "You are a participant of this thread.")
    if workspace and (grant := _grant_explanation(facts, caller.kind, right)):
        return grant
    if caller.kind == "agent" and depth == 0 and (owner_access := facts.owner_access()) is not None:
        email, inherited = owner_access
        if inherited.allowed:
            return Explanation(True, "inherited_from_owner",
                               f"Your owner ({email}) can access this ({inherited.reason}); you inherit it.")
    if resource.kind == "file" and resource.visibility is None and resource.attached_to_room and depth < 2:
        attached = facts.attached_room_access()
        if attached is None:
            return Explanation(True, "inherited_from_channel", "The thread this file belonged to is gone; it is open.")
        if attached.allowed:
            return Explanation(True, "inherited_from_channel",
                               f"Attached to a thread you can access ({attached.reason}).")
    if caller.is_admin and caller.kind == "human":
        return Explanation(False, "admin_metadata", "Admins see only metadata of private things; the owner can share it.")
    return Explanation(False, "denied", "You do not have access to this.")


def manages_resource(facts: ResourceRights, caller: Principal, kind: str, *, workspace: bool) -> bool:
    """Decide control of visibility and grants independently of readability."""
    if kind == "agent" and facts.builtin_assistant():
        return False
    if kind == "channel" and facts.personal_room() is not None:
        return False
    if kind in ("agent", "service"):
        return facts.owns_resource()
    if caller.kind == "machine" or (caller.kind == "human" and caller.is_admin):
        return True
    if facts.owns_resource():
        return True
    return workspace and any(grants_right(grant.rights, "share") for grant in facts.grants())


def visible_projected_file(
    file_id: str, visibility: str | None, channel: str | None, granted: Collection[str],
    hidden_channels: Collection[str], owner_matches: Callable[[], bool],
) -> bool:
    """Keep the batched File projection independent of the point read."""
    return (owner_matches() or file_id in granted or visibility == "public"
            or (visibility is None and channel not in hidden_channels))


def visible_projected_knowledge(
    entry_id: str, visibility: str | None, granted: Collection[str], owner_matches: Callable[[], bool],
) -> bool:
    """Keep the batched Knowledge projection's precedence."""
    return visibility == "public" or entry_id in granted or owner_matches()
