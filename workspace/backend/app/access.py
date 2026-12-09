# -*- coding: utf-8 -*-
"""Identity hydration, membership writes and legacy Workspace Access entry points."""

import secrets
from typing import Optional

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.business.access import ROLE_RANK as ROLE_RANK, role_at_least as role_at_least
from app.firebase_auth import verify_identity_claims
from app.models import User, Workspace, WorkspaceCollaborator, WorkspaceMembership

def extract_bearer(authorization: Optional[str]) -> Optional[str]:
    """Extract the token from an `Authorization: Bearer <id>` header."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def repeats_machine_token(token: Optional[str], authorization: Optional[str]) -> bool:
    """Older machine clients repeat X-Workspace-Token as a Bearer header.

    This only identifies the wire format; callers must still validate the
    credential against the requested workspace or connection.
    """
    bearer = extract_bearer(authorization)
    return bool(token and bearer and secrets.compare_digest(token.encode(), bearer.encode()))


# ---------------------------------------------------------------------------
# User resolution
# ---------------------------------------------------------------------------

def _insert_user_or_get_winner(db: Session, candidate: User) -> tuple[User, bool]:
    return _profile_insert(db, candidate)


def get_or_create_user(db: Session, claims: dict) -> Optional[User]:
    return _profile_hydration(db, claims)


def resolve_current_user(db: Session, authorization: Optional[str]) -> Optional[User]:
    return _signed_person(db, authorization)


def get_or_create_user_by_email(db: Session, email: str) -> User:
    """Resolve (or create) a User row by email alone — for inviting a teammate
    who hasn't logged in yet. The row starts with no provider uid; it's
    backfilled by get_or_create_user the first time they actually sign in.
    Does NOT commit.
    """
    email = email.strip().lower()
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None:
        user, _created = _insert_user_or_get_winner(db, User(email=email))
    return user


# ---------------------------------------------------------------------------
# Membership reconciliation (lazy migration bridge)
# ---------------------------------------------------------------------------

def _ensure_membership(db: Session, workspace_id: str, user_id: str, role: str) -> None:
    """Create a membership row if the user isn't already a member.

    Never downgrades or overrides an existing role — explicit role changes win.
    """
    existing = db.execute(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.user_id == user_id,
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(WorkspaceMembership(workspace_id=workspace_id, user_id=user_id, role=role))


def reconcile_memberships(db: Session, user: User) -> None:
    """Backfill membership rows from pre-v1.0 email-keyed access.

    Workspaces this user created (`creator_email`) → owner; collaborator rows
    (editor→member, viewer→viewer). This is the migration bridge: an existing
    user inherits their workspaces the first time they sign in, with no bulk
    data migration. Create-if-missing only. Does NOT commit.
    """
    email = user.email

    owned = db.execute(
        select(Workspace).where(
            func.lower(Workspace.creator_email) == email,
            Workspace.status != "deleted",
        )
    ).scalars().all()
    for ws in owned:
        _ensure_membership(db, ws.id, user.id, "owner")

    collabs = db.execute(
        select(WorkspaceCollaborator).where(WorkspaceCollaborator.email == email)
    ).scalars().all()
    for c in collabs:
        role = "member" if (c.role or "editor") == "editor" else "viewer"
        _ensure_membership(db, c.workspace_id, user.id, role)

    # Sessions run with autoflush disabled, so flush the new rows now — callers
    # (e.g. the auto-provision check) must be able to see them in a subsequent
    # query within the same transaction.
    db.flush()


def memberships_need_backfill(db: Session, user: User) -> bool:
    """Whether reconcile_memberships / first-run provisioning have work to do.

    Read-only. True when the user has no membership at all, or when a
    workspace they created (`creator_email`) or a collaborator row of theirs
    has no membership row yet — exactly the cases in which
    reconcile_memberships would insert something. A returning user who is
    fully migrated gets False, so the caller can skip the row lock and writes.
    """
    has_membership = db.execute(
        select(WorkspaceMembership.workspace_id)
        .where(WorkspaceMembership.user_id == user.id)
        .limit(1)
    ).first()
    if not has_membership:
        return True

    email = user.email

    def missing(workspace_id_column):
        return ~exists().where(
            WorkspaceMembership.workspace_id == workspace_id_column,
            WorkspaceMembership.user_id == user.id,
        )

    owned_missing = db.execute(
        select(Workspace.id)
        .where(
            func.lower(Workspace.creator_email) == email,
            Workspace.status != "deleted",
            missing(Workspace.id),
        )
        .limit(1)
    ).first()
    if owned_missing:
        return True

    collab_missing = db.execute(
        select(WorkspaceCollaborator.id)
        .where(
            WorkspaceCollaborator.email == email,
            missing(WorkspaceCollaborator.workspace_id),
        )
        .limit(1)
    ).first()
    return collab_missing is not None


def default_workspace_name(user: User, accept_language: Optional[str] = None) -> str:
    """'Mia's workspace' (or 'Mia 的工作区'): a first workspace named for its owner,
    so it reads as theirs next to workspaces they are invited to."""
    name = (user.display_name or "").strip() or (user.email or "").split("@")[0]
    name = name.split()[0] if name and " " in name and name.isascii() else name
    name = name[:40] or "My"
    if (accept_language or "").lower().startswith("zh"):
        return f"{name} 的工作区"
    return f"{name}'s workspace"


# ---------------------------------------------------------------------------
# Access verification
# ---------------------------------------------------------------------------

def bind_workspace_access_reads(
    *, signed_role, email_role, machine_token, workspace_gate, signed_person, profile_hydration, profile_insert,
    workspace_lookup, workspace_filter_query,
):
    global _signed_role, _email_role, _machine_token, _workspace_gate
    global _signed_person, _profile_hydration, _profile_insert, _workspace_lookup, _workspace_filter_query
    _signed_role = signed_role
    _email_role = email_role
    _machine_token = machine_token
    _workspace_gate = workspace_gate
    _signed_person = signed_person
    _profile_hydration = profile_hydration
    _profile_insert = profile_insert
    _workspace_lookup = workspace_lookup
    _workspace_filter_query = workspace_filter_query


def resolve_user_role(db: Session, workspace: Workspace, authorization: Optional[str]) -> Optional[str]:
    return _signed_role(db, workspace, authorization)


def _role_for_email(db: Session, workspace: Workspace, email: str) -> Optional[str]:
    return _email_role(db, workspace, email)


def resolve_machine_token(db: Session, token: str):
    return _machine_token(db, token)


def verify_workspace_access(
    workspace: Workspace,
    token: Optional[str],
    authorization: Optional[str],
    db: Optional[Session] = None,
    min_role: Optional[str] = None,
) -> bool:
    return _workspace_gate(workspace, token, authorization, db, min_role)


def resolve_workspace(db: Session, network: str) -> Optional[Workspace]:
    return _workspace_lookup(db, network)


def workspace_filter(identifier: str):
    return _workspace_filter_query(identifier)
