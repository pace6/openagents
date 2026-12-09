"""PostgreSQL implementations of the shared Access resource reads."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import and_, func, or_, select, true
from sqlalchemy.orm import Session

from app.access_inputs import BUILTIN_GROUPS, RESOURCE_KINDS, Resource, _clean_agent_name, get_request_agent_name
from app.business.access import (
    Explanation, NamedAgent, PersonalRoom, Principal, ResourceRead, WorkspaceAccessSnapshot,
    explain_resource, grantee_identities, grants_right, hidden_personal_rooms, legacy_collaborator_role,
    manages_resource, owns_resource, resource_principal, visible_projected_file, visible_projected_knowledge,
)
from app.business.access import normalized_email as _norm
from app.business.room_lifecycle import can_manage_room
from app.business.room_names import VISIBILITY_ALIASES as _VISIBILITY_ALIASES
from app.business.room_names import normalize_visibility
from app.business.sharing import acts_as_agent, agent_owned_by, directory_hidden_agents, service_agent_available
from app.business.shared_facts import Agent, Room
from app.models import (
    AgentService, Channel, ChannelHumanMember, ChannelMember, FileRecord, KnowledgeEntry, Node,
    ResourceGrant, SecurityGroup, SecurityGroupMember, ThreadGuest, ThreadGuestLink, User, Workspace, WorkspaceCollaborator,
    WorkspaceMember, WorkspaceMembership,
)
from app.services.guest_identity import guest_agent_id


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _has_right(rights, right: str) -> bool:
    return grants_right(rights, right)


def is_machine_caller(workspace: Workspace | WorkspaceAccessSnapshot | None, token: Optional[str],
                      db: Optional[Session] = None) -> bool:
    """True when the caller presented a machine credential: the workspace
    token, or (when `db` is given) a per-device token of this workspace."""
    if not token:
        return False
    if workspace is None:
        return True
    if workspace.password_hash and token == workspace.password_hash:
        return True
    if db is not None:
        row = db.execute(
            select(Node.id).where(Node.token == token, Node.workspace_id == workspace.id,
                                  Node.scope_channel.is_(None))
        ).first()
        return row is not None
    return False


def caller_email(db: Session, authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    from app.infrastructure.postgres.access_identity import resolve_current_user
    try:
        user = resolve_current_user(db, authorization)
    except Exception:
        return None
    return _norm(user.email) if user else None


def _load_workspace(
    db: Session, workspace: Workspace | WorkspaceAccessSnapshot | str | None,
) -> Workspace | WorkspaceAccessSnapshot | None:
    if workspace is None or isinstance(workspace, (Workspace, WorkspaceAccessSnapshot)):
        return workspace
    return db.execute(select(Workspace).where(Workspace.id == str(workspace))).scalar_one_or_none()


def is_workspace_member(db: Session, workspace: Workspace, email: str) -> bool:
    """Same notion of membership as app.access.resolve_user_role: an explicit
    membership row, or the legacy creator/collaborator email match."""
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is not None:
        row = db.execute(
            select(WorkspaceMembership.role).where(
                WorkspaceMembership.workspace_id == workspace.id,
                WorkspaceMembership.user_id == user.id,
            )
        ).first()
        if row is not None:
            return True
    if _norm(workspace.creator_email) == email:
        return True
    collab = db.execute(
        select(WorkspaceCollaborator.email).where(
            WorkspaceCollaborator.workspace_id == workspace.id,
            WorkspaceCollaborator.email == email,
        )
    ).first()
    return collab is not None


def role_for_email(db: Session, workspace: Workspace, email: Optional[str]) -> Optional[str]:
    """Membership role of `email` in `workspace` (membership row, else the
    legacy creator/collaborator match). None when not a member."""
    email = _norm(email)
    if not email:
        return None
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is not None:
        m = db.execute(
            select(WorkspaceMembership.role).where(
                WorkspaceMembership.workspace_id == workspace.id,
                WorkspaceMembership.user_id == user.id,
            )
        ).first()
        if m is not None:
            return m[0]
    if _norm(workspace.creator_email) == email:
        return "owner"
    for c in (workspace.collaborators or []):
        if c.email == email:
            return legacy_collaborator_role(c.role)
    return None


def can_manage_thread_settings(db, principal, channel, *, people=None):
    """Normal thread controls require ownership or an admin who has joined."""
    if principal.machine:
        return True
    email = principal.owner_email if principal.is_agent else principal.email
    owner = _norm(channel.owner_email)
    if people is None:
        people = channel_participant_emails(db, channel) if email and email != owner and principal.is_admin else ()
    return can_manage_room(email, owner, is_admin=principal.is_admin, people=people)


def resolve_message_sender(db: Session, workspace_id: str, source: str) -> Principal | None:
    """The principal who sent the message, for the read check."""
    wid = str(workspace_id)
    if source.startswith("human:") and "@" in source:
        email = source[len("human:"):]
        ws = db.get(Workspace, wid)
        return Principal("human", email=email, role=role_for_email(db, ws, email) if ws else None, workspace_id=wid)
    if source.startswith("openagents:"):
        name = source[len("openagents:"):]
        m = db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == wid, WorkspaceMember.agent_name == name,
        )).scalar_one_or_none()
        if m is not None:
            return Principal("agent", agent_name=name, owner_email=m.owner_email, workspace_id=wid)
    return None


def resolve_principal(db: Session, workspace: Workspace | WorkspaceAccessSnapshot | str | None, token: Optional[str],
                      authorization: Optional[str], agent_name: Optional[str] = None) -> Principal:
    """Resolve the caller that this resource read can act for."""
    ws = _load_workspace(db, workspace)
    wid = str(ws.id) if ws is not None else (str(workspace) if isinstance(workspace, str) else None)
    return resource_principal(_PrincipalFacts(db, ws, wid, token, authorization, agent_name), wid)


def builtin_group_ids(db: Session, workspace_id: str) -> Dict[str, str]:
    """Read-only {kind: id} of the builtins that exist (hot path: never
    writes; a workspace without them has no grants targeting them either)."""
    rows = db.execute(
        select(SecurityGroup.kind, SecurityGroup.id).where(
            SecurityGroup.workspace_id == str(workspace_id),
            SecurityGroup.kind.in_([k for k, _ in BUILTIN_GROUPS]),
        )
    ).all()
    return {k: i for k, i in rows}


def workspace_human_roles(db: Session, workspace: Workspace) -> Dict[str, str]:
    """{email: role} for every human in the workspace (memberships ∪ legacy
    collaborators ∪ creator). Membership rows win."""
    out: Dict[str, str] = {}
    creator = _norm(workspace.creator_email)
    if creator:
        out[creator] = "owner"
    for c in (workspace.collaborators or []):
        if c.email and c.email not in out:
            out[c.email] = legacy_collaborator_role(c.role)
    rows = db.execute(
        select(User.email, WorkspaceMembership.role)
        .join(WorkspaceMembership, WorkspaceMembership.user_id == User.id)
        .where(WorkspaceMembership.workspace_id == workspace.id)
    ).all()
    for email, role in rows:
        if email:
            out[_norm(email)] = role
    return out


def workspace_human_role(db: Session, workspace: Workspace | WorkspaceAccessSnapshot, email: Optional[str]) -> Optional[str]:
    """One person's entry from workspace_human_roles, without loading everyone."""
    email = _norm(email)
    if not email:
        return None
    role = db.execute(
        select(WorkspaceMembership.role)
        .join(User, WorkspaceMembership.user_id == User.id)
        .where(WorkspaceMembership.workspace_id == workspace.id, func.lower(User.email) == email)
        .limit(1)
    ).scalar()
    if role:
        return role
    for c in (workspace.collaborators or []):
        if _norm(c.email) == email:
            return legacy_collaborator_role(c.role)
    return "owner" if _norm(workspace.creator_email) == email else None


def group_members(db: Session, workspace: Workspace, group: SecurityGroup) -> List[dict]:
    """Members of a group: explicit rows for custom groups; derived for the
    builtins (everyone = all humans + all agents; guest = humans with role
    guest)."""
    if group.kind == "custom":
        rows = db.execute(
            select(SecurityGroupMember).where(SecurityGroupMember.group_id == group.id)
            .order_by(SecurityGroupMember.created_at.asc())
        ).scalars().all()
        return [{
            "principal_kind": r.principal_kind,
            "principal_id": r.principal_id,
            "added_by": r.added_by,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        } for r in rows]
    humans = workspace_human_roles(db, workspace)
    out = []
    for email, role in sorted(humans.items()):
        if group.kind == "guest" and role != "guest":
            continue
        out.append({"principal_kind": "human", "principal_id": email, "added_by": None, "created_at": None})
    if group.kind == "everyone":
        agents = db.execute(
            select(WorkspaceMember.agent_name).where(
                WorkspaceMember.workspace_id == workspace.id,
                WorkspaceMember.status != "removed",
            ).order_by(WorkspaceMember.agent_name.asc())
        ).scalars().all()
        out.extend({"principal_kind": "agent", "principal_id": a, "added_by": None, "created_at": None}
                   for a in agents)
    return out


def _explicit_group_ids(db: Session, workspace_id: str, pairs: Sequence[Tuple[str, str]]) -> Set[str]:
    pairs = [(k, i) for k, i in pairs if k and i]
    if not pairs:
        return set()
    conds = [
        (SecurityGroupMember.principal_kind == k) & (SecurityGroupMember.principal_id == i)
        for k, i in pairs
    ]
    return set(db.execute(
        select(SecurityGroupMember.group_id)
        .join(SecurityGroup, SecurityGroup.id == SecurityGroupMember.group_id)
        .where(SecurityGroup.workspace_id == str(workspace_id), or_(*conds))
    ).scalars().all())


def principal_group_ids(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    """Groups containing the principal: derived builtins + explicit rows. An
    agent also carries its owner's groups (inheritance). Cached on the
    principal for the request.

    `everyone` = everyone who is in the workspace. That includes a human the
    workspace let in but could not name (an open workspace's visitor, or a
    token-only client posting as ``human:user`` with no sender email — the
    Launcher/CLI path): they could already see every team agent in M1, and
    the `everyone` grant is the model's equivalent of "public" for agents.
    Only explicit (custom-group / direct) grants need an identity."""
    if principal._group_ids is not None:
        return principal._group_ids
    ids: Set[str] = set()
    if not principal.machine:
        builtin = builtin_group_ids(db, workspace_id)
        if builtin.get("everyone"):
            ids.add(builtin["everyone"])
        if principal.is_guest and builtin.get("guest"):
            ids.add(builtin["guest"])
        pairs = grantee_identities(principal)
        if pairs:
            ids |= _explicit_group_ids(db, workspace_id, pairs)
    principal._group_ids = ids
    return ids


def _identity_pairs(db: Session, workspace_id: str, principal: Principal) -> List[Tuple[str, str]]:
    """Every grantee (kind, id) that reaches this principal: itself, its
    groups, and — for an agent — its owner and the owner's groups."""
    pairs = grantee_identities(principal)
    pairs.extend(("group", gid) for gid in principal_group_ids(db, workspace_id, principal))
    return pairs


def owner_label_for(owner: Optional[str]) -> Optional[str]:
    """'human:<email>' → '<email>'; 'openagents:<agent>' → '@<agent>'."""
    if not owner:
        return None
    if owner.startswith("human:"):
        return owner[len("human:"):]
    if owner.startswith("openagents:"):
        return "@" + owner[len("openagents:"):]
    return owner


def principal_owner_string(principal: Principal) -> Optional[str]:
    if principal.kind == "agent":
        return f"openagents:{principal.agent_name}"
    if principal.email:
        return f"human:{principal.email}"
    return None


def resource_for_channel(channel: Channel | Room) -> Resource:
    owner = f"human:{_norm(channel.owner_email)}" if _norm(channel.owner_email) else None
    return Resource("channel", channel.name, owner, normalize_visibility(channel.visibility, "public") or "public",
                    channel_name=channel.name, obj=channel)


def resource_for_agent(member: WorkspaceMember | Agent) -> Resource:
    owner = f"human:{_norm(member.owner_email)}" if _norm(member.owner_email) else None
    return Resource("agent", member.agent_name, owner, None, obj=member)


def service_resource(service):
    return Resource("service", service.id, f"human:{service.owner_email}", None, obj=service)


def can_use_service(db, wid, viewer, service):
    member = db.get(WorkspaceMember, (str(wid), service.agent_name))
    return bool(service_agent_available(member, service.owner_email)
                and allowed(db, viewer, service_resource(service), "act", str(wid)))


def _builtin_assistant_names(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    """Each signed-in member can use the server-managed assistant personally.

    Check both the provisioned member and its server-managed config; an agent
    merely calling itself Yumi or declaring a cloud type must not qualify.
    This grants use only, never management or access to other resources.
    """
    from app.models import CloudAgentConfig
    from app.services.yumi_identity import YUMI_AGENT_NAME, YUMI_AGENT_TYPE, YUMI_PROVIDER
    wid = str(workspace_id)
    if principal.workspace_id != wid:
        return set()
    if principal.kind == "human":
        ws = db.get(Workspace, wid)
        if not principal.email or ws is None or not role_for_email(db, ws, principal.email):
            return set()
    elif principal.kind == "agent":
        caller = db.get(WorkspaceMember, (wid, principal.agent_name))
        if caller is None or caller.status == "removed":
            return set()
    else:
        return set()
    return set(db.execute(select(WorkspaceMember.agent_name).join(
        CloudAgentConfig,
        (CloudAgentConfig.workspace_id == WorkspaceMember.workspace_id)
        & (CloudAgentConfig.agent_name == WorkspaceMember.agent_name),
    ).where(
        WorkspaceMember.workspace_id == wid,
        WorkspaceMember.agent_name == YUMI_AGENT_NAME,
        WorkspaceMember.agent_type == YUMI_AGENT_TYPE,
        WorkspaceMember.status != "removed",
        CloudAgentConfig.provider == YUMI_PROVIDER,
    )).scalars().all())


def resource_for_file(record: FileRecord) -> Resource:
    owner = record.owner or record.uploaded_by
    vis = normalize_visibility(record.visibility, None)
    if vis is None and not record.channel_name:
        vis = "public"  # unattached legacy files stay reachable
    return Resource("file", record.id, owner, vis, channel_name=record.channel_name, obj=record)


def resource_for_knowledge(entry: KnowledgeEntry) -> Resource:
    owner = entry.owner or entry.created_by
    return Resource("knowledge", entry.id, owner, normalize_visibility(entry.visibility, "public") or "public",
                    obj=entry)


def load_resource(db: Session, workspace_id: str, kind: str, resource_id: str) -> Optional[Resource]:
    wid = str(workspace_id)
    if kind == "service":
        service = db.execute(select(AgentService).where(AgentService.workspace_id == wid, AgentService.id == resource_id)).scalar_one_or_none()
        return Resource("service", service.id, f"human:{service.owner_email}", None, obj=service) if service else None
    if kind == "channel":
        ch = db.execute(select(Channel).where(Channel.workspace_id == wid, Channel.name == resource_id,
                                              Channel.status != "deleted")).scalar_one_or_none()
        return resource_for_channel(ch) if ch else None
    if kind == "agent":
        m = db.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == wid,
                                                     WorkspaceMember.agent_name == resource_id,
                                                     WorkspaceMember.status != "removed")).scalar_one_or_none()
        return resource_for_agent(m) if m else None
    if kind == "file":
        f = db.execute(select(FileRecord).where(FileRecord.workspace_id == wid,
                                                FileRecord.id == resource_id)).scalar_one_or_none()
        return resource_for_file(f) if f else None
    if kind == "knowledge":
        k = db.execute(select(KnowledgeEntry).where(KnowledgeEntry.workspace_id == wid,
                                                    KnowledgeEntry.id == resource_id)).scalar_one_or_none()
        return resource_for_knowledge(k) if k else None
    if kind == "browser_context":
        return Resource("browser_context", resource_id, None, "public")
    return None


def _grant_is_live(g: ResourceGrant, now: Optional[datetime] = None) -> bool:
    if g.revoked_at is not None:
        return False
    if g.expires_at is not None:
        exp = g.expires_at if g.expires_at.tzinfo else g.expires_at.replace(tzinfo=timezone.utc)
        if exp <= (now or _now()):
            return False
    return True


def active_grants(db: Session, workspace_id: str, resource_kind: Optional[str] = None,
                  resource_id: Optional[str] = None, grantee: Optional[Tuple[str, str]] = None) -> List[ResourceGrant]:
    q = select(ResourceGrant).where(
        ResourceGrant.workspace_id == str(workspace_id),
        ResourceGrant.revoked_at.is_(None),
    )
    if resource_kind:
        q = q.where(ResourceGrant.resource_kind == resource_kind)
    if resource_id is not None:
        q = q.where(ResourceGrant.resource_id == resource_id)
    if grantee:
        q = q.where(ResourceGrant.grantee_kind == grantee[0], ResourceGrant.grantee_id == grantee[1])
    now = _now()
    return [g for g in db.execute(q.order_by(ResourceGrant.created_at.asc())).scalars().all()
            if _grant_is_live(g, now)]


def grants_for_pairs(db: Session, workspace_id: str, pairs: Sequence[Tuple[str, str]],
                     resource_kind: Optional[str] = None,
                     resource_ids: Optional[Iterable[str]] = None) -> List[ResourceGrant]:
    """Active grants reaching any of the (grantee_kind, grantee_id) pairs."""
    pairs = [(k, i) for k, i in pairs if k and i]
    if not pairs:
        return []
    conds = [(ResourceGrant.grantee_kind == k) & (ResourceGrant.grantee_id == i) for k, i in pairs]
    q = select(ResourceGrant).where(
        ResourceGrant.workspace_id == str(workspace_id),
        ResourceGrant.revoked_at.is_(None),
        or_(*conds),
    )
    if resource_kind:
        q = q.where(ResourceGrant.resource_kind == resource_kind)
    if resource_ids is not None:
        ids = list(resource_ids)
        if not ids:
            return []
        q = q.where(ResourceGrant.resource_id.in_(ids))
    now = _now()
    return [g for g in db.execute(q).scalars().all() if _grant_is_live(g, now)]


def groups_and_grants_for_viewer(
    db: Session, workspace_id: str, principal: Principal,
) -> tuple[list[SecurityGroup], list[ResourceGrant]]:
    group_ids = principal_group_ids(db, workspace_id, principal)
    groups = []
    if group_ids:
        groups = list(db.execute(
            select(SecurityGroup).where(SecurityGroup.id.in_(list(group_ids)))
        ).scalars().all())
    if principal.machine:
        return groups, []
    return groups, grants_for_pairs(db, workspace_id, _identity_pairs(db, workspace_id, principal))


def _owner_matches(db: Session, workspace_id: str, principal: Principal, owner: Optional[str]) -> bool:
    def agent_owner(name: str) -> str | None:
        row = db.execute(select(WorkspaceMember.owner_email).where(
            WorkspaceMember.workspace_id == str(workspace_id),
            WorkspaceMember.agent_name == name,
        )).first()
        return row[0] if row is not None else None

    return owns_resource(principal, owner, agent_owner)


def _is_participant(db: Session, principal: Principal, channel: Channel | Room) -> bool:
    if principal.kind == "human" and principal.email:
        row = db.execute(
            select(ChannelHumanMember.user_email).where(
                ChannelHumanMember.channel_id == channel.id,
                ChannelHumanMember.user_email == principal.email,
            )
        ).first()
        return row is not None
    if principal.kind == "agent":
        row = db.execute(
            select(ChannelMember.agent_name).where(
                ChannelMember.channel_id == channel.id,
                ChannelMember.agent_name == principal.agent_name,
            )
        ).first()
        return row is not None
    return False


def _owner_principal(db: Session, workspace_id: str, principal: Principal) -> Optional[Principal]:
    """The agent's human owner as a principal (for inheritance)."""
    if principal.kind != "agent" or not principal.owner_email:
        return None
    ws = _load_workspace(db, workspace_id)
    role = role_for_email(db, ws, principal.owner_email) if ws is not None else None
    return Principal("human", email=principal.owner_email, role=role, workspace_id=str(workspace_id))


def thread_shared_agent_names(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    """Agents opted in by their owner, shared only with current thread members.

    This grants read/act, never share. Existing grants are independent. Removing
    either person or the agent from the thread ends this path to access.
    """
    from sqlalchemy.orm import aliased
    from app.models import ChannelAgentSharing
    email = principal.owner_email if principal.is_agent else principal.email
    if not email:
        return set()
    # Few workspaces opt in at all. Probe for that first: PostgreSQL spends far
    # longer planning the seven-way join below than executing it.
    if db.execute(
        select(ChannelAgentSharing.channel_id)
        .join(Channel, Channel.id == ChannelAgentSharing.channel_id)
        .where(Channel.workspace_id == str(workspace_id), ChannelAgentSharing.enabled.is_(True))
        .limit(1)
    ).first() is None:
        return set()
    recipient = aliased(ChannelHumanMember)
    owner = aliased(ChannelHumanMember)
    return set(db.execute(
        select(WorkspaceMember.agent_name)
        .join(ChannelMember, ChannelMember.agent_name == WorkspaceMember.agent_name)
        .join(Channel, Channel.id == ChannelMember.channel_id)
        .join(ChannelAgentSharing, ChannelAgentSharing.channel_id == Channel.id)
        .join(recipient, recipient.channel_id == Channel.id)
        .join(owner, owner.channel_id == Channel.id)
        .where(Channel.workspace_id == str(workspace_id),
               WorkspaceMember.workspace_id == str(workspace_id),
               WorkspaceMember.status != "removed",
               ChannelAgentSharing.enabled.is_(True),
               ChannelAgentSharing.owner_email == func.lower(WorkspaceMember.owner_email),
               owner.user_email == ChannelAgentSharing.owner_email,
               recipient.user_email == email)
    ).scalars().all())


def explain(db: Session, principal: Principal, resource: Resource, right: str = "read",
            workspace_id: Optional[str] = None, _depth: int = 0, include_thread_sharing: bool = True) -> Explanation:
    """Evaluate access using the current facts for this resource."""
    wid = str(workspace_id or principal.workspace_id or "")
    facts = _ResourceFacts(db, wid, principal, resource, right, _depth, include_thread_sharing)
    return explain_resource(
        facts, principal, ResourceRead(resource.kind, resource.visibility, bool(resource.channel_name)),
        right, workspace=bool(wid), depth=_depth, include_thread_sharing=include_thread_sharing,
    )


def allowed(db: Session, principal: Principal, resource: Resource, right: str = "read",
            workspace_id: Optional[str] = None) -> bool:
    return explain(db, principal, resource, right, workspace_id).allowed


def can_manage(db: Session, principal: Principal, resource: Resource, workspace_id: Optional[str] = None) -> bool:
    """May the principal change visibility / grants of this resource: owner,
    admin, machine, or a holder of the `share` right."""
    wid = str(workspace_id or principal.workspace_id or "")
    facts = _ResourceFacts(db, wid, principal, resource, "share", 0, True)
    return manages_resource(facts, principal, resource.kind, workspace=bool(wid))


def can_view_channel(db: Session, workspace_id: str, principal: Principal, channel: Channel | Room) -> bool:
    if principal.machine:
        return True
    return allowed(db, principal, resource_for_channel(channel), "read", workspace_id)


def hidden_channel_names(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    """Private channels this principal may NOT see. Empty for machines."""
    if principal.machine:
        return set()
    from app.infrastructure.postgres.permission_cache import cached
    # Every principal attribute the computation reads joins the key.
    identity = [principal.kind, principal.email, principal.role, principal.agent_name, principal.owner_email]
    return set(cached(db, "hidden-channels", workspace_id, identity,
                      lambda: sorted(_hidden_channel_names(db, workspace_id, principal))))


def _hidden_channel_names(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    wid = str(workspace_id)
    private = db.execute(
        select(Channel.id, Channel.name, Channel.owner_email).where(
            Channel.workspace_id == wid,
            Channel.visibility == "private",
        )
    ).all()
    from app.services.personal_assistant import personal_channels
    personal = personal_channels(db, wid)
    personal_hidden = hidden_personal_rooms(principal, personal)
    if not private:
        return personal_hidden
    visible_ids: Set[str] = set()
    visible_names: Set[str] = set()
    emails = set()
    if principal.kind == "human" and principal.email:
        emails.add(principal.email)
    if principal.kind == "agent" and principal.owner_email:
        emails.add(principal.owner_email)
    ids = [cid for cid, _, _ in private]
    if emails:
        visible_ids |= set(db.execute(
            select(ChannelHumanMember.channel_id).where(
                ChannelHumanMember.channel_id.in_(ids),
                ChannelHumanMember.user_email.in_(list(emails)),
            )
        ).scalars().all())
        for cid, name, owner in private:
            if _norm(owner) in emails:
                visible_ids.add(cid)
    if principal.kind == "agent":
        visible_ids |= set(db.execute(
            select(ChannelMember.channel_id).where(
                ChannelMember.channel_id.in_(ids),
                ChannelMember.agent_name == principal.agent_name,
            )
        ).scalars().all())
    pairs = _identity_pairs(db, wid, principal)
    for g in grants_for_pairs(db, wid, pairs, "channel"):
        if _has_right(g.rights, "read"):
            visible_names.add(g.resource_id)
    return personal_hidden | {name for cid, name, _ in private if cid not in visible_ids and name not in visible_names}


def can_start_agent_thread(db, workspace_id, principal, member):
    return explain(db, principal, resource_for_agent(member), "act", workspace_id, include_thread_sharing=False).allowed


def explicit_agent_access(db, workspace_id, principal, members):
    """Owner and grant access for ordinary agents and a human principal."""
    pairs = _identity_pairs(db, workspace_id, principal)
    resources = [resource_for_agent(member) for member in members]
    granted = {grant.resource_id for grant in grants_for_pairs(
        db, workspace_id, pairs, "agent", [resource.id for resource in resources]
    ) if _has_right(grant.rights, "act")}
    return granted | {resource.id for resource in resources
                      if _owner_matches(db, workspace_id, principal, resource.owner)}


def can_use_agent(db: Session, workspace_id: str, principal: Principal, member: WorkspaceMember | Agent,
                  *, include_thread_sharing: bool = True) -> bool:
    """May this principal see/mention/start requests with the agent?"""
    if acts_as_agent(principal.kind, principal.agent_name, member.agent_name):
        return True
    return explain(db, principal, resource_for_agent(member), "act", workspace_id,
                   include_thread_sharing=include_thread_sharing).allowed


def hidden_agent_names(db: Session, workspace_id: str, principal: Principal,
                       members: Optional[Iterable[WorkspaceMember]] = None) -> Set[str]:
    """Agents this principal may not see. Empty for machines."""
    if principal.machine:
        return set()
    wid = str(workspace_id)
    if members is None:
        members = db.execute(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == wid,
                WorkspaceMember.status != "removed",
            )
        ).scalars().all()
    members = list(members)
    if not members:
        return set()
    emails = set()
    if principal.kind == "human" and principal.email:
        emails.add(principal.email)
    if principal.kind == "agent" and principal.owner_email:
        emails.add(principal.owner_email)
    granted: Set[str] = thread_shared_agent_names(db, wid, principal)
    if any(m.agent_name == "yumi" for m in members):
        granted.update(_builtin_assistant_names(db, wid, principal))
    pairs = _identity_pairs(db, wid, principal)
    for g in grants_for_pairs(db, wid, pairs, "agent", [m.agent_name for m in members]):
        if _has_right(g.rights, "read"):
            granted.add(g.resource_id)
    return directory_hidden_agents(members, granted, emails, principal.kind, principal.agent_name)


def can_read_file(db: Session, workspace_id: str, principal: Principal, record: FileRecord) -> bool:
    if principal.machine:
        return True
    return allowed(db, principal, resource_for_file(record), "read", workspace_id)


def can_read_knowledge(db: Session, workspace_id: str, principal: Principal, entry: KnowledgeEntry) -> bool:
    if principal.machine:
        return True
    return allowed(db, principal, resource_for_knowledge(entry), "read", workspace_id)


def _owned_file_agents(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    """Request-local ownership lookup; never cache authorization across requests."""
    if principal.kind != "human" or not principal.email:
        return set()
    return set(db.execute(select(WorkspaceMember.agent_name).where(
        WorkspaceMember.workspace_id == str(workspace_id),
        func.lower(func.trim(WorkspaceMember.owner_email)) == principal.email,
    )).scalars().all())


def file_read_clause(db: Session, workspace_id: str, principal: Principal):
    """SQL equivalent of filter_files, applied before counting and pagination."""
    if principal.machine:
        return true()
    wid = str(workspace_id)
    hidden = hidden_channel_names(db, wid, principal)
    pairs = _identity_pairs(db, wid, principal)
    granted = thread_shared_agent_names(db, wid, principal)
    granted.update(g.resource_id for g in grants_for_pairs(db, wid, pairs, "file")
                   if _has_right(g.rights, "read"))
    owner = func.coalesce(func.nullif(FileRecord.owner, ""), FileRecord.uploaded_by)
    visibility = func.lower(func.trim(FileRecord.visibility))
    inherited = or_(visibility.is_(None), visibility.not_in(list(_VISIBILITY_ALIASES) + ["private"]))
    clauses = [
        visibility.in_(["public", "workspace", "team"]),
        and_(inherited, or_(FileRecord.channel_name.is_(None), FileRecord.channel_name == "",
                            FileRecord.channel_name.not_in(hidden))),
        FileRecord.id.in_(granted),
    ]
    if principal.kind == "human" and principal.email and "@" in principal.email:
        clauses.append(and_(func.substr(owner, 1, 6) == "human:",
                            func.lower(func.trim(func.substr(owner, 7))) == principal.email))
        clauses.append(owner.in_([f"openagents:{name}" for name in _owned_file_agents(db, wid, principal)]))
    elif principal.kind == "agent" and principal.agent_name:
        clauses.append(owner == f"openagents:{principal.agent_name}")
    return or_(*clauses)


def file_metadata_many(db: Session, workspace_id: str, principal: Principal,
                       records: Sequence[FileRecord]) -> Dict[str, dict]:
    """Equivalent to resource_meta for files, with bounded batch queries."""
    if not records:
        return {}
    wid = str(workspace_id)
    resources = [resource_for_file(r) for r in records]
    channels = {r.channel_name for r in resources if r.visibility is None and r.channel_name}
    channel_visibility = dict(db.execute(select(Channel.name, Channel.visibility).where(
        Channel.workspace_id == wid, Channel.name.in_(channels))).all()) if channels else {}
    manage_all = principal.machine or (principal.kind == "human" and principal.is_admin)
    owned_agents = _owned_file_agents(db, wid, principal) if not manage_all else set()
    shared = set()
    if not manage_all:
        pairs = _identity_pairs(db, wid, principal)
        shared = {g.resource_id for g in grants_for_pairs(db, wid, pairs, "file", [r.id for r in resources])
                  if _has_right(g.rights, "share")}
    result = {}
    for resource in resources:
        owner = resource.owner or ""
        owned = False
        if owner.startswith("human:"):
            email = _norm(owner[6:])
            owned = bool(email and "@" in email and principal.kind == "human" and principal.email == email)
        elif owner.startswith("openagents:"):
            name = owner[11:]
            owned = ((principal.kind == "agent" and principal.agent_name == name) or
                     (principal.kind == "human" and name in owned_agents))
        effective = resource.visibility
        if effective is None:
            effective = normalize_visibility(channel_visibility.get(resource.channel_name), "public") or "public"
        result[resource.id] = {
            "owner": resource.owner, "owner_label": owner_label_for(resource.owner),
            "visibility": resource.visibility, "effective_visibility": effective,
            "can_manage": bool(manage_all or owned or resource.id in shared),
        }
    return result


def filter_files(db: Session, workspace_id: str, principal: Principal,
                 records: Sequence[FileRecord]) -> List[FileRecord]:
    """Bulk version of can_read_file for list endpoints: one pass over the
    hidden-channel set and the principal's file grants."""
    if principal.machine or not records:
        return list(records)
    wid = str(workspace_id)
    hidden_channels = hidden_channel_names(db, wid, principal)
    granted: Set[str] = thread_shared_agent_names(db, wid, principal)
    pairs = _identity_pairs(db, wid, principal)
    for g in grants_for_pairs(db, wid, pairs, "file", [r.id for r in records]):
        if _has_right(g.rights, "read"):
            granted.add(g.resource_id)
    out = []
    for record in records:
        resource = resource_for_file(record)
        if visible_projected_file(
            record.id, resource.visibility, record.channel_name, granted, hidden_channels,
            lambda: _owner_matches(db, wid, principal, resource.owner),
        ):
            out.append(record)
    return out


def filter_knowledge(db: Session, workspace_id: str, principal: Principal,
                     entries: Sequence[KnowledgeEntry]) -> List[KnowledgeEntry]:
    if principal.machine or not entries:
        return list(entries)
    wid = str(workspace_id)
    granted: Set[str] = thread_shared_agent_names(db, wid, principal)
    pairs = _identity_pairs(db, wid, principal)
    for g in grants_for_pairs(db, wid, pairs, "knowledge", [e.id for e in entries]):
        if _has_right(g.rights, "read"):
            granted.add(g.resource_id)
    out = []
    for entry in entries:
        resource = resource_for_knowledge(entry)
        if visible_projected_knowledge(
            entry.id, resource.visibility, granted, lambda: _owner_matches(db, wid, principal, resource.owner),
        ):
            out.append(entry)
    return out


def channel_participant_emails(db: Session, channel: Channel) -> Set[str]:
    return set(db.execute(
        select(ChannelHumanMember.user_email).where(ChannelHumanMember.channel_id == channel.id)
    ).scalars().all())


def agent_usable_by(db: Session, workspace_id: str, agent_names: Iterable[str]) -> Dict[str, dict]:
    """{agent: {everyone, groups:[{id,name}], people, agents}} from the active
    agent grants, in one query."""
    names = list(agent_names)
    out = {n: {"everyone": False, "groups": [], "people": 0, "agents": 0} for n in names}
    if not names:
        return out
    wid = str(workspace_id)
    groups = {g.id: g for g in db.execute(
        select(SecurityGroup).where(SecurityGroup.workspace_id == wid)
    ).scalars().all()}
    now = _now()
    rows = db.execute(
        select(ResourceGrant).where(
            ResourceGrant.workspace_id == wid,
            ResourceGrant.resource_kind == "agent",
            ResourceGrant.resource_id.in_(names),
            ResourceGrant.revoked_at.is_(None),
        )
    ).scalars().all()
    seen = set()
    for g in rows:
        if not _grant_is_live(g, now) or not _has_right(g.rights, "act"):
            continue
        key = (g.resource_id, g.grantee_kind, g.grantee_id)
        if key in seen:
            continue
        seen.add(key)
        entry = out.setdefault(g.resource_id, {"everyone": False, "groups": [], "people": 0, "agents": 0})
        if g.grantee_kind == "group":
            grp = groups.get(g.grantee_id)
            if grp is None:
                continue
            if grp.kind == "everyone":
                entry["everyone"] = True
            else:
                entry["groups"].append({"id": grp.id, "name": grp.name})
        elif g.grantee_kind == "human":
            entry["people"] += 1
        elif g.grantee_kind == "agent":
            entry["agents"] += 1
    return out


def legacy_agent_visibility(usable: dict) -> str:
    """What old clients read as the personal/team flag: mirrors the
    `everyone` grant."""
    return "team" if usable.get("everyone") else "personal"


def grantee_emails(db: Session, workspace_id: str, agent_name: str) -> Set[str]:
    """People holding a direct grant on the agent (legacy name)."""
    return {g.grantee_id for g in active_grants(db, workspace_id, "agent", agent_name)
            if g.grantee_kind == "human"}


def granted_agent_names(db: Session, workspace_id: str, email: Optional[str]) -> Set[str]:
    email = _norm(email)
    if not email:
        return set()
    return {g.resource_id for g in active_grants(db, workspace_id, "agent", grantee=("human", email))}


def is_agent_owner(principal: Principal, member: WorkspaceMember) -> bool:
    return agent_owned_by(principal.kind, principal.email, principal.owner_email, member.owner_email)


def grantee_label(db: Session, workspace_id: str, grantee_kind: str, grantee_id: str) -> str:
    if grantee_kind == "group":
        g = db.execute(select(SecurityGroup).where(SecurityGroup.id == grantee_id)).scalar_one_or_none()
        return g.name if g else grantee_id
    if grantee_kind == "agent":
        m = db.execute(select(WorkspaceMember.display_name).where(
            WorkspaceMember.workspace_id == str(workspace_id), WorkspaceMember.agent_name == grantee_id)).first()
        return (m[0] if m and m[0] else None) or f"@{grantee_id}"
    u = db.execute(select(User.display_name).where(User.email == _norm(grantee_id))).first()
    return (u[0] if u and u[0] else None) or grantee_id


def grant_preview(db: Session, workspace_id: str, resource: Resource) -> List[dict]:
    """Preview the resources covered by a legacy grant."""
    wid = str(workspace_id)
    items: List[dict] = []
    if resource.kind == "channel":
        ch: Channel = resource.obj
        items.append({"kind": "channel", "id": ch.name, "title": ch.title or ch.name})
        files = db.execute(
            select(FileRecord.id, FileRecord.filename).where(
                FileRecord.workspace_id == wid, FileRecord.channel_name == ch.name, FileRecord.status == "active",
            ).order_by(FileRecord.created_at.asc())
        ).all()
        items.extend({"kind": "file", "id": fid, "title": fname} for fid, fname in files)
        from app.models import KanbanTask
        tasks = db.execute(
            select(KanbanTask.id, KanbanTask.title).where(
                KanbanTask.workspace_id == wid, KanbanTask.channel_name == ch.name,
            )
        ).all()
        items.extend({"kind": "task", "id": tid, "title": title} for tid, title in tasks)
    elif resource.kind == "file":
        f: FileRecord = resource.obj
        items.append({"kind": "file", "id": f.id, "title": f.filename})
    elif resource.kind == "knowledge":
        k: KnowledgeEntry = resource.obj
        items.append({"kind": "knowledge", "id": k.id, "title": k.title})
    else:
        items.append({"kind": resource.kind, "id": resource.id, "title": resource.id})
    return items


def resource_meta(db: Session, workspace_id: str, principal: Principal, resource: Resource) -> dict:
    """The owner/visibility block files and knowledge responses carry."""
    vis = resource.visibility
    effective = vis
    if resource.kind == "file" and vis is None:
        effective = "public"
        if resource.channel_name:
            ch = db.execute(select(Channel.visibility).where(
                Channel.workspace_id == str(workspace_id), Channel.name == resource.channel_name)).first()
            if ch is not None:
                effective = normalize_visibility(ch[0], "public") or "public"
    return {
        "owner": resource.owner,
        "owner_label": owner_label_for(resource.owner),
        "visibility": vis,
        "effective_visibility": effective,
        "can_manage": can_manage(db, principal, resource, workspace_id),
    }


class _PrincipalFacts:
    def __init__(self, db, workspace, workspace_id, token, authorization, agent_name):
        self.db = db
        self.workspace = workspace
        self.workspace_id = workspace_id
        self.token = token
        self.authorization = authorization
        self.agent_name = agent_name

    def verified_email(self) -> str | None:
        return caller_email(self.db, self.authorization)

    def verified_role(self) -> str | None:
        from app.infrastructure.postgres.access_identity import resolve_user_role

        return resolve_user_role(self.db, self.workspace, self.authorization) if self.workspace is not None else None

    def uses_authoritative_bearer(self) -> bool:
        from app.access import repeats_machine_token

        return bool(self.authorization and not repeats_machine_token(self.token, self.authorization))

    def legacy_machine(self) -> bool:
        return bool(self.workspace is not None and self.workspace.legacy_machine_access)

    def open_without_token(self) -> bool:
        return bool(self.workspace is not None and not self.workspace.password_hash and not self.workspace.require_login)

    def has_machine_credential(self) -> bool:
        return bool(self.token and is_machine_caller(self.workspace, self.token, self.db))

    def named_agent(self) -> NamedAgent | None:
        name = _clean_agent_name(self.agent_name) or get_request_agent_name()
        if not name or not self.workspace_id:
            return None
        member = workspace_agent(self.db, self.workspace_id, name)
        return NamedAgent(member.agent_name, member.owner_email) if member is not None else None


class _ResourceFacts:
    def __init__(self, db, workspace, principal, resource, right, depth, include_thread_sharing):
        self.db = db
        self.workspace = workspace
        self.principal = principal
        self.resource = resource
        self.right = right
        self.depth = depth
        self.include_thread_sharing = include_thread_sharing

    def assistant(self) -> bool | None:
        if not self.builtin_assistant():
            return None
        return self.principal.kind == "human" and self.resource.id in _builtin_assistant_names(
            self.db, self.workspace, self.principal,
        )

    def builtin_assistant(self) -> bool:
        from app.services.personal_assistant import is_yumi

        return is_yumi(self.db, self.workspace, self.resource.id)

    def personal_room(self) -> PersonalRoom | None:
        from app.services.personal_assistant import is_personal_channel

        room = self.resource.obj
        workspace_id = self.workspace if isinstance(room, Room) else None
        if room is not None and is_personal_channel(self.db, room, workspace_id=workspace_id):
            return PersonalRoom(room.owner_email)
        return None

    def room_participant(self) -> bool:
        return self.resource.obj is not None and _is_participant(self.db, self.principal, self.resource.obj)

    def attached_room_access(self) -> Explanation | None:
        room = self.db.execute(select(Channel).where(
            Channel.workspace_id == self.workspace,
            Channel.name == self.resource.channel_name,
        )).scalar_one_or_none()
        if room is None:
            return None
        return explain(self.db, self.principal, resource_for_channel(room), self.right, self.workspace,
                       _depth=self.depth + 1)

    def owns_resource(self):
        return _owner_matches(self.db, self.workspace, self.principal, self.resource.owner)

    def grants(self):
        return grants_for_pairs(self.db, self.workspace, _identity_pairs(self.db, self.workspace, self.principal),
                                self.resource.kind, [self.resource.id])

    def group_label(self, group):
        row = self.db.execute(select(SecurityGroup).where(SecurityGroup.id == group)).scalar_one_or_none()
        return row.name if row else "a group"

    def shared_in_room(self):
        return self.resource.id in thread_shared_agent_names(self.db, self.workspace, self.principal)

    def owner_access(self):
        owner = _owner_principal(self.db, self.workspace, self.principal)
        if owner is not None:
            return owner.email, explain(self.db, owner, self.resource, self.right, self.workspace, _depth=1,
                                        include_thread_sharing=self.include_thread_sharing)


def can_view_channel_name(db: Session, workspace_id: str, viewer: Principal, channel_name: Optional[str]) -> bool:
    """Name-based variant; unknown channels are visible (nothing to protect)."""
    if viewer.machine or not channel_name:
        return True
    ch = db.execute(
        select(Channel).where(Channel.workspace_id == workspace_id, Channel.name == channel_name)
    ).scalar_one_or_none()
    if ch is None:
        return True
    return can_view_channel(db, workspace_id, viewer, ch)


def guest_agent_live(db: Session, workspace_id, channel_name: str, member: WorkspaceMember | None) -> bool:
    if member is None or member.status == "removed":
        return False
    gid = guest_agent_id(member.owner_email)
    guest = db.get(ThreadGuest, gid) if gid else None
    if guest is None or guest.revoked_at is not None:
        return False
    link = db.get(ThreadGuestLink, guest.link_id)
    if (link is None or link.revoked_at is not None or str(link.workspace_id) != str(workspace_id)
            or link.channel_name != channel_name or not link.can_post or not link.allow_guest_agents):
        return False
    expires_at = link.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            return False
    channel = db.execute(select(Channel).where(
        Channel.workspace_id == str(workspace_id), Channel.name == channel_name)).scalar_one_or_none()
    return channel is not None and db.get(ChannelMember, (channel.id, member.agent_name)) is not None


def scoped_node(db: Session, workspace_id, token: str | None) -> Node | None:
    if not token or len(token) > 256:
        return None
    node = db.execute(select(Node).where(Node.token == token, Node.workspace_id == str(workspace_id),
                                         Node.scope_channel.isnot(None))).scalar_one_or_none()
    if node is None:
        return None
    member = db.get(WorkspaceMember, (str(workspace_id), node.scope_agent))
    return node if guest_agent_live(db, workspace_id, node.scope_channel, member) else None


def workspace_agent(db: Session, workspace_id: str, name: str) -> WorkspaceMember | None:
    return db.execute(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace_id,
        WorkspaceMember.agent_name == name,
    )).scalar_one_or_none()
