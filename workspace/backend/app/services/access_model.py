"""Legacy Sharing writes and compatibility entry points for Access reads."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.access_inputs import (
    BUILTIN_GROUPS as BUILTIN_GROUPS,
    DEFAULT_RIGHTS as DEFAULT_RIGHTS,
    GRANTEE_KINDS as GRANTEE_KINDS,
    PRINCIPAL_KINDS as PRINCIPAL_KINDS,
    RESOURCE_KINDS as RESOURCE_KINDS,
    RIGHTS as RIGHTS,
    Resource as Resource,
    get_request_agent_name as get_request_agent_name,
    reset_request_agent_name as reset_request_agent_name,
    set_request_agent_name as set_request_agent_name,
)
from app.business.access import Principal as Principal
from app.business.access import Explanation, WorkspaceAccessSnapshot, grants_right
from app.business.access import normalized_email as _norm
from app.business.room_names import normalize_visibility as normalize_visibility
from app.models import (
    Channel, ChannelHumanMember, ChannelMember, FileRecord, KnowledgeEntry, ResourceGrant,
    SecurityGroup, User, Workspace, WorkspaceMember,
)


_AGENT_SOURCE_RE = re.compile(r"^openagents:([A-Za-z0-9][A-Za-z0-9_.\-]*)$")


def bind_access_resource_reads(reads):
    global _reads
    _reads = reads


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_rights(rights: Optional[Iterable[str]]) -> List[str]:
    if not rights:
        return list(DEFAULT_RIGHTS)
    out = [r for r in RIGHTS if r in {str(x).strip().lower() for x in rights}]
    return out or list(DEFAULT_RIGHTS)


def _has_right(rights, right: str) -> bool:
    return grants_right(rights, right)


def agent_name_from_source(source) -> Optional[str]:
    """'openagents:<name>' → name; anything else → None."""
    if not isinstance(source, str):
        return None
    m = _AGENT_SOURCE_RE.match(source.strip())
    return m.group(1) if m else None


def agent_name_from_request(headers=None, query=None, body=None) -> Optional[str]:
    """The agent an authenticated machine call acts for (shared helper in
    app.services.agent_identity: header X-Agent-Name, else source=openagents:<name>)."""
    from app.services.agent_identity import agent_name_from_request as _shared
    return _shared(headers, query, body)


def get_or_create_builtin_groups(db: Session, workspace_id: str) -> Dict[str, SecurityGroup]:
    """{'everyone': group, 'guest': group} — created lazily per workspace."""
    workspace_id = str(workspace_id)
    rows = db.execute(
        select(SecurityGroup).where(
            SecurityGroup.workspace_id == workspace_id,
            SecurityGroup.kind.in_([k for k, _ in BUILTIN_GROUPS]),
        )
    ).scalars().all()
    out = {g.kind: g for g in rows}
    if all(kind in out for kind, _ in BUILTIN_GROUPS):
        return out
    # Race-safe creation (ON CONFLICT DO NOTHING) on the session's connection,
    # then re-read through the ORM.
    _ensure_builtin_groups_conn(db.connection(), workspace_id)
    rows = db.execute(
        select(SecurityGroup).where(
            SecurityGroup.workspace_id == workspace_id,
            SecurityGroup.kind.in_([k for k, _ in BUILTIN_GROUPS]),
        )
    ).scalars().all()
    return {g.kind: g for g in rows}


def _insert_ignore(connection, table, values: dict, conflict_cols: Sequence[str]) -> None:
    """INSERT … ON CONFLICT DO NOTHING through Core (so column types — the
    UUID columns in particular — get their bind processing on every dialect)."""
    name = connection.dialect.name
    if name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as _insert
        stmt = _insert(table).values(**values).on_conflict_do_nothing(index_elements=list(conflict_cols))
    elif name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
        stmt = _insert(table).values(**values).on_conflict_do_nothing(index_elements=list(conflict_cols))
    else:  # pragma: no cover - other dialects: best effort
        from sqlalchemy import insert as _insert
        stmt = _insert(table).values(**values)
    connection.execute(stmt)


def _ensure_builtin_groups_conn(connection, workspace_id: str) -> Dict[str, str]:
    """Connection-level twin of get_or_create_builtin_groups (used inside the
    WorkspaceMember after_insert hook, where no Session is available).
    Race-safe via ON CONFLICT DO NOTHING."""
    t = SecurityGroup.__table__
    out: Dict[str, str] = {}
    for kind, name in BUILTIN_GROUPS:
        _insert_ignore(connection, t, {
            "id": str(uuid.uuid4()), "workspace_id": str(workspace_id), "name": name, "slug": kind,
            "kind": kind, "created_by": "system", "created_at": _now(),
        }, ("workspace_id", "slug"))
        row = connection.execute(
            select(t.c.id).where(t.c.workspace_id == str(workspace_id), t.c.slug == kind)
        ).first()
        if row is not None:
            out[kind] = row[0]
    return out


def create_grant(db: Session, workspace_id: str, *, resource_kind: str, resource_id: str,
                 grantee_kind: str, grantee_id: str, rights: Optional[Iterable[str]] = None,
                 scope=None, expires_at: Optional[datetime] = None, budget=None,
                 granted_by: Optional[str] = None, note: Optional[str] = None) -> Tuple[ResourceGrant, bool]:
    """Idempotent on (resource, grantee, rights): returns (grant, created)."""
    from app.services.personal_assistant import require_group_agent, require_shareable_channel
    if resource_kind == "agent":
        require_group_agent(db, workspace_id, resource_id)
    elif resource_kind == "channel":
        resource = load_resource(db, workspace_id, "channel", resource_id)
        if resource is not None:
            require_shareable_channel(db, resource.obj)
    if grantee_kind == "human":
        grantee_id = _norm(grantee_id) or grantee_id
    rights = normalize_rights(rights)
    for g in active_grants(db, workspace_id, resource_kind, resource_id, (grantee_kind, grantee_id)):
        if sorted(g.rights or []) == sorted(rights) and g.expires_at == expires_at:
            return g, False
    g = ResourceGrant(
        id=str(uuid.uuid4()), workspace_id=str(workspace_id), resource_kind=resource_kind,
        resource_id=resource_id, grantee_kind=grantee_kind, grantee_id=grantee_id, rights=rights,
        scope=scope, expires_at=expires_at, budget=budget, granted_by=granted_by, note=note,
    )
    db.add(g)
    db.flush()
    return g, True


def revoke_grant(db: Session, grant: ResourceGrant, by: Optional[str]) -> None:
    if grant.revoked_at is None:
        grant.revoked_at = _now()
        grant.revoked_by = by
        db.flush()


def revoke_grants(db: Session, workspace_id: str, *, resource_kind: str, resource_id: str,
                  grantee_kind: str, grantee_id: str, by: Optional[str]) -> int:
    if grantee_kind == "human":
        grantee_id = _norm(grantee_id) or grantee_id
    n = 0
    for g in active_grants(db, workspace_id, resource_kind, resource_id, (grantee_kind, grantee_id)):
        revoke_grant(db, g, by)
        n += 1
    return n


def add_channel_participant(db: Session, channel: Channel, email: str) -> bool:
    from app.services.personal_assistant import require_shareable_channel
    if _norm(email) != _norm(channel.owner_email):
        require_shareable_channel(db, channel)
    email = _norm(email)
    if not email:
        return False
    existing = db.execute(
        select(ChannelHumanMember).where(
            ChannelHumanMember.channel_id == channel.id,
            ChannelHumanMember.user_email == email,
        )
    ).scalar_one_or_none()
    if existing:
        return False
    db.add(ChannelHumanMember(channel_id=channel.id, user_email=email))
    db.flush()
    return True


def remove_channel_participant(db: Session, channel: Channel, email: str) -> bool:
    email = _norm(email)
    row = db.execute(
        select(ChannelHumanMember).where(
            ChannelHumanMember.channel_id == channel.id,
            ChannelHumanMember.user_email == email,
        )
    ).scalar_one_or_none()
    if not row:
        return False
    db.delete(row)
    db.flush()
    return True


def add_channel_agent(db: Session, channel: Channel, agent_name: str) -> bool:
    from app.services.personal_assistant import require_group_agent, require_shareable_channel
    require_group_agent(db, channel.workspace_id, agent_name)
    require_shareable_channel(db, channel)
    existing = db.execute(
        select(ChannelMember).where(ChannelMember.channel_id == channel.id, ChannelMember.agent_name == agent_name)
    ).scalar_one_or_none()
    if existing:
        return False
    db.add(ChannelMember(channel_id=channel.id, agent_name=agent_name))
    db.flush()
    return True


def grant_candidates(db: Session, workspace: Workspace, kinds: Optional[Iterable[str]] = None,
                     exclude: Optional[Iterable[str]] = None) -> dict:
    """Everything a grant can target in this workspace: humans (collaborators
    + members), agents, groups (builtins first)."""
    kinds = set(kinds or GRANTEE_KINDS)
    exclude = set(exclude or [])
    out = {"humans": [], "agents": [], "groups": []}
    if "human" in kinds:
        names = {}
        emails = workspace_human_roles(db, workspace)
        if emails:
            rows = db.execute(select(User.email, User.display_name).where(User.email.in_(list(emails)))).all()
            names = {e: n for e, n in rows}
        for email, role in sorted(emails.items()):
            if email in exclude:
                continue
            out["humans"].append({"kind": "human", "id": email, "label": names.get(email) or email, "role": role})
    if "agent" in kinds:
        agents = db.execute(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == workspace.id,
                WorkspaceMember.status != "removed",
            ).order_by(WorkspaceMember.agent_name.asc())
        ).scalars().all()
        for m in agents:
            if m.agent_name in exclude:
                continue
            out["agents"].append({"kind": "agent", "id": m.agent_name,
                                  "label": m.display_name or f"@{m.agent_name}", "owner_email": _norm(m.owner_email)})
    if "group" in kinds:
        get_or_create_builtin_groups(db, str(workspace.id))
        groups = db.execute(
            select(SecurityGroup).where(SecurityGroup.workspace_id == workspace.id)
        ).scalars().all()
        order = {"everyone": 0, "guest": 1, "custom": 2}
        for g in sorted(groups, key=lambda g: (order.get(g.kind, 9), g.name.lower())):
            if g.id in exclude:
                continue
            out["groups"].append({"kind": "group", "id": g.id, "label": g.name, "group_kind": g.kind,
                                  "builtin": g.kind != "custom"})
    return out


def is_machine_caller(workspace: Workspace | WorkspaceAccessSnapshot | None, token: Optional[str],
                      db: Optional[Session] = None) -> bool:
    return _reads.is_machine_caller(workspace, token, db)


def caller_email(db: Session, authorization: Optional[str]) -> Optional[str]:
    return _reads.caller_email(db, authorization)


def is_workspace_member(db: Session, workspace: Workspace, email: str) -> bool:
    return _reads.is_workspace_member(db, workspace, email)


def role_for_email(db: Session, workspace: Workspace, email: Optional[str]) -> Optional[str]:
    return _reads.role_for_email(db, workspace, email)


def can_manage_thread_settings(db, principal, channel, *, people=None):
    return _reads.can_manage_thread_settings(db, principal, channel, people=people)


def resolve_message_sender(db: Session, workspace_id: str, source: str) -> Principal | None:
    return _reads.resolve_message_sender(db, workspace_id, source)


def resolve_principal(db: Session, workspace: Workspace | WorkspaceAccessSnapshot | str | None, token: Optional[str],
                      authorization: Optional[str], agent_name: Optional[str] = None) -> Principal:
    return _reads.resolve_principal(db, workspace, token, authorization, agent_name)


def builtin_group_ids(db: Session, workspace_id: str) -> Dict[str, str]:
    return _reads.builtin_group_ids(db, workspace_id)


def workspace_human_roles(db: Session, workspace: Workspace) -> Dict[str, str]:
    return _reads.workspace_human_roles(db, workspace)


def workspace_human_role(db: Session, workspace: Workspace | WorkspaceAccessSnapshot, email: Optional[str]) -> Optional[str]:
    return _reads.workspace_human_role(db, workspace, email)


def group_members(db: Session, workspace: Workspace, group: SecurityGroup) -> List[dict]:
    return _reads.group_members(db, workspace, group)


def principal_group_ids(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    return _reads.principal_group_ids(db, workspace_id, principal)


def _identity_pairs(db: Session, workspace_id: str, principal: Principal) -> List[Tuple[str, str]]:
    return _reads._identity_pairs(db, workspace_id, principal)


def owner_label_for(owner: Optional[str]) -> Optional[str]:
    return _reads.owner_label_for(owner)


def principal_owner_string(principal: Principal) -> Optional[str]:
    return _reads.principal_owner_string(principal)


def resource_for_channel(channel: Channel) -> Resource:
    return _reads.resource_for_channel(channel)


def resource_for_agent(member: WorkspaceMember) -> Resource:
    return _reads.resource_for_agent(member)


def service_resource(service):
    return _reads.service_resource(service)


def can_use_service(db, wid, viewer, service):
    return _reads.can_use_service(db, wid, viewer, service)


def resource_for_file(record: FileRecord) -> Resource:
    return _reads.resource_for_file(record)


def resource_for_knowledge(entry: KnowledgeEntry) -> Resource:
    return _reads.resource_for_knowledge(entry)


def load_resource(db: Session, workspace_id: str, kind: str, resource_id: str) -> Optional[Resource]:
    return _reads.load_resource(db, workspace_id, kind, resource_id)


def active_grants(db: Session, workspace_id: str, resource_kind: Optional[str] = None,
                  resource_id: Optional[str] = None, grantee: Optional[Tuple[str, str]] = None) -> List[ResourceGrant]:
    return _reads.active_grants(db, workspace_id, resource_kind, resource_id, grantee)


def grants_for_pairs(db: Session, workspace_id: str, pairs: Sequence[Tuple[str, str]],
                     resource_kind: Optional[str] = None,
                     resource_ids: Optional[Iterable[str]] = None) -> List[ResourceGrant]:
    return _reads.grants_for_pairs(db, workspace_id, pairs, resource_kind, resource_ids)


def _owner_principal(db: Session, workspace_id: str, principal: Principal) -> Optional[Principal]:
    return _reads._owner_principal(db, workspace_id, principal)


def thread_shared_agent_names(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    return _reads.thread_shared_agent_names(db, workspace_id, principal)


def explain(db: Session, principal: Principal, resource: Resource, right: str = "read",
            workspace_id: Optional[str] = None, _depth: int = 0, include_thread_sharing: bool = True) -> Explanation:
    return _reads.explain(db, principal, resource, right, workspace_id, _depth, include_thread_sharing)


def allowed(db: Session, principal: Principal, resource: Resource, right: str = "read",
            workspace_id: Optional[str] = None) -> bool:
    return _reads.allowed(db, principal, resource, right, workspace_id)


def can_manage(db: Session, principal: Principal, resource: Resource, workspace_id: Optional[str] = None) -> bool:
    return _reads.can_manage(db, principal, resource, workspace_id)


def can_view_channel(db: Session, workspace_id: str, principal: Principal, channel: Channel) -> bool:
    return _reads.can_view_channel(db, workspace_id, principal, channel)


def hidden_channel_names(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    return _reads.hidden_channel_names(db, workspace_id, principal)


def can_start_agent_thread(db, workspace_id, principal, member):
    return _reads.can_start_agent_thread(db, workspace_id, principal, member)


def explicit_agent_access(db, workspace_id, principal, members):
    return _reads.explicit_agent_access(db, workspace_id, principal, members)


def can_use_agent(db: Session, workspace_id: str, principal: Principal, member: WorkspaceMember) -> bool:
    return _reads.can_use_agent(db, workspace_id, principal, member)


def hidden_agent_names(db: Session, workspace_id: str, principal: Principal,
                       members: Optional[Iterable[WorkspaceMember]] = None) -> Set[str]:
    return _reads.hidden_agent_names(db, workspace_id, principal, members)


def can_read_file(db: Session, workspace_id: str, principal: Principal, record: FileRecord) -> bool:
    return _reads.can_read_file(db, workspace_id, principal, record)


def can_read_knowledge(db: Session, workspace_id: str, principal: Principal, entry: KnowledgeEntry) -> bool:
    return _reads.can_read_knowledge(db, workspace_id, principal, entry)


def file_read_clause(db: Session, workspace_id: str, principal: Principal):
    return _reads.file_read_clause(db, workspace_id, principal)


def file_metadata_many(db: Session, workspace_id: str, principal: Principal,
                       records: Sequence[FileRecord]) -> Dict[str, dict]:
    return _reads.file_metadata_many(db, workspace_id, principal, records)


def filter_files(db: Session, workspace_id: str, principal: Principal,
                 records: Sequence[FileRecord]) -> List[FileRecord]:
    return _reads.filter_files(db, workspace_id, principal, records)


def filter_knowledge(db: Session, workspace_id: str, principal: Principal,
                     entries: Sequence[KnowledgeEntry]) -> List[KnowledgeEntry]:
    return _reads.filter_knowledge(db, workspace_id, principal, entries)


def channel_participant_emails(db: Session, channel: Channel) -> Set[str]:
    return _reads.channel_participant_emails(db, channel)


def agent_usable_by(db: Session, workspace_id: str, agent_names: Iterable[str]) -> Dict[str, dict]:
    return _reads.agent_usable_by(db, workspace_id, agent_names)


def legacy_agent_visibility(usable: dict) -> str:
    return _reads.legacy_agent_visibility(usable)


def grantee_emails(db: Session, workspace_id: str, agent_name: str) -> Set[str]:
    return _reads.grantee_emails(db, workspace_id, agent_name)


def granted_agent_names(db: Session, workspace_id: str, email: Optional[str]) -> Set[str]:
    return _reads.granted_agent_names(db, workspace_id, email)


def is_agent_owner(principal: Principal, member: WorkspaceMember) -> bool:
    return _reads.is_agent_owner(principal, member)


def grantee_label(db: Session, workspace_id: str, grantee_kind: str, grantee_id: str) -> str:
    return _reads.grantee_label(db, workspace_id, grantee_kind, grantee_id)


def grant_preview(db: Session, workspace_id: str, resource: Resource) -> List[dict]:
    return _reads.grant_preview(db, workspace_id, resource)


def resource_meta(db: Session, workspace_id: str, principal: Principal, resource: Resource) -> dict:
    return _reads.resource_meta(db, workspace_id, principal, resource)


def can_view_channel_name(db: Session, workspace_id: str, viewer: Principal, channel_name: Optional[str]) -> bool:
    return _reads.can_view_channel_name(db, workspace_id, viewer, channel_name)


def guest_agent_live(db, workspace_id, channel_name, member):
    return _reads.guest_agent_live(db, workspace_id, channel_name, member)


def scoped_node(db, workspace_id, token):
    return _reads.scoped_node(db, workspace_id, token)
