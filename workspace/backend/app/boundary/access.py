"""Bind HTTP callers to the shared Access read operations."""

from __future__ import annotations

from typing import Dict, Iterable, Optional, Set

from sqlalchemy.orm import Session

from app.access_inputs import Resource
from app.business.access import Principal, WorkspaceAccessSnapshot
from app.models import Channel, ResourceGrant, SecurityGroup, Workspace, WorkspaceMember


def bind_access_reads(reads):
    global _reads
    _reads = reads


def is_workspace_member(db: Session, workspace: Workspace, email: str) -> bool:
    return _reads.is_workspace_member(db, workspace, email)


def can_manage_thread_settings(db, principal, channel, *, people=None):
    return _reads.can_manage_thread_settings(db, principal, channel, people=people)


def resolve_principal(db: Session, workspace: Workspace | WorkspaceAccessSnapshot | str | None, token: Optional[str],
                      authorization: Optional[str], agent_name: Optional[str] = None) -> Principal:
    return _reads.resolve_principal(db, workspace, token, authorization, agent_name)


def can_manage(db: Session, principal: Principal, resource: Resource, workspace_id: Optional[str] = None) -> bool:
    return _reads.can_manage(db, principal, resource, workspace_id)


def can_view_channel(db: Session, workspace_id: str, principal: Principal, channel: Channel) -> bool:
    return _reads.can_view_channel(db, workspace_id, principal, channel)


def hidden_channel_names(db: Session, workspace_id: str, principal: Principal) -> Set[str]:
    return _reads.hidden_channel_names(db, workspace_id, principal)


def can_start_agent_thread(db, workspace_id, principal, member):
    return _reads.can_start_agent_thread(db, workspace_id, principal, member)


def can_use_agent(db: Session, workspace_id: str, principal: Principal, member: WorkspaceMember) -> bool:
    return _reads.can_use_agent(db, workspace_id, principal, member)


def hidden_agent_names(db: Session, workspace_id: str, principal: Principal,
                       members: Optional[Iterable[WorkspaceMember]] = None) -> Set[str]:
    return _reads.hidden_agent_names(db, workspace_id, principal, members)


def agent_usable_by(db: Session, workspace_id: str, agent_names: Iterable[str]) -> Dict[str, dict]:
    return _reads.agent_usable_by(db, workspace_id, agent_names)


def legacy_agent_visibility(usable: dict) -> str:
    return _reads.legacy_agent_visibility(usable)


def is_agent_owner(principal: Principal, member: WorkspaceMember) -> bool:
    return _reads.is_agent_owner(principal, member)


def can_view_channel_name(db: Session, workspace_id: str, viewer: Principal, channel_name: Optional[str]) -> bool:
    return _reads.can_view_channel_name(db, workspace_id, viewer, channel_name)


def resolve_viewer(db: Session, workspace: Workspace | WorkspaceAccessSnapshot | str | None,
                   token: Optional[str], authorization: Optional[str], agent_name: Optional[str] = None) -> Principal:
    return _reads.resolve_principal(db, workspace, token, authorization, agent_name)


def load_resource(db: Session, workspace_id: str, kind: str, resource_id: str) -> Optional[Resource]:
    return _reads.load_resource(db, workspace_id, kind, resource_id)


def explain(db: Session, principal: Principal, resource: Resource, right: str,
            workspace_id: Optional[str] = None):
    return _reads.explain(db, principal, resource, right, workspace_id)


def groups_and_grants_for_viewer(
    db: Session, workspace_id: str, principal: Principal,
) -> tuple[list[SecurityGroup], list[ResourceGrant]]:
    return _reads.groups_and_grants_for_viewer(db, workspace_id, principal)
