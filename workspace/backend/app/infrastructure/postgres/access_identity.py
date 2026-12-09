"""PostgreSQL facts for the general Workspace credential reads."""

import re
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import access as identity
from app.business.access import ConnectionTrust, allows_workspace, legacy_collaborator_role, role_at_least
from app.models import Node, User, Workspace, WorkspaceMembership
from app.request_auth import request_cached


@request_cached(database=True)
def resolve_user_role(db: Session, workspace: Workspace, authorization: Optional[str]) -> Optional[str]:
    """Return the caller's role in this workspace from their identity bearer.

    Prefers an explicit WorkspaceMembership row; falls back to legacy
    email-based access (creator_email → owner, collaborator → member/viewer) so
    access works before the user has logged in and been reconciled. Returns None
    if the caller has no identity or no access.
    """
    bearer = identity.extract_bearer(authorization)
    if not bearer:
        return None
    claims = identity.verify_identity_claims(bearer)
    if not claims:
        return None
    email = (claims.get("email") or "").strip().lower()
    if not email:
        return None

    from app.infrastructure.postgres.permission_cache import cached
    role = cached(db, "role", workspace.id, [email], lambda: _role_for_email(db, workspace, email))
    if role is not None:
        # A signed-in person using the workspace: who is online (presence.py).
        from app.services.presence import note_seen
        note_seen(workspace.id, email)
    return role


def _role_for_email(db: Session, workspace: Workspace, email: str) -> Optional[str]:
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is not None:
        membership = db.execute(
            select(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == workspace.id,
                WorkspaceMembership.user_id == user.id,
            )
        ).scalar_one_or_none()
        if membership is not None:
            return membership.role

    # Legacy email fallbacks (pre-reconciliation access).
    if workspace.creator_email and workspace.creator_email.strip().lower() == email:
        return "owner"
    for c in (workspace.collaborators or []):
        if c.email == email:
            return legacy_collaborator_role(c.role)
    return None


def resolve_machine_token(db: Session, token: str):
    """Map a machine token to (workspace, node) — the single source of truth.

    Two credential classes exist: the shared workspace token
    (workspaces.password_hash, legacy + manual connections) and per-node
    tokens (nodes.token, minted at pairing redeem). This helper is used by
    BOTH the access check and /v1/token/resolve so the two can never disagree
    about what a token means (the failure mode behind "agn connect says
    invalid token while the same token heartbeats fine").

    Returns (workspace, node|None), or (None, None) when the token matches
    nothing. `node` is set only for node tokens — callers use it to attribute
    joins to a device.
    """
    if not token:
        return None, None
    ws = db.execute(
        select(Workspace).where(
            Workspace.password_hash == token,
            Workspace.status != "deleted",
        )
    ).scalar_one_or_none()
    if ws is not None:
        return ws, None
    node = db.execute(select(Node).where(Node.token == token)).scalar_one_or_none()
    if node is not None:
        ws = db.execute(
            select(Workspace).where(
                Workspace.id == node.workspace_id,
                Workspace.status != "deleted",
            )
        ).scalar_one_or_none()
        if ws is not None:
            return ws, node
    return None, None


class _WorkspaceCredentials:
    def __init__(self, workspace: Workspace, token: str | None, authorization: str | None, db: Session | None):
        self.workspace = workspace
        self.token = token
        self.authorization = authorization
        self.db = db

    def deleted(self) -> bool:
        return self.workspace.status == "deleted"

    def uses_authoritative_bearer(self) -> bool:
        return bool(self.authorization and not identity.repeats_machine_token(self.token, self.authorization))

    def shared_token_matches(self) -> bool:
        return bool(self.workspace.password_hash and self.token and self.token == self.workspace.password_hash)

    def open_without_token(self) -> bool:
        return not self.workspace.password_hash and not self.workspace.require_login

    def _session(self) -> Session | None:
        if self.db is None:
            self.db = Session.object_session(self.workspace)
        return self.db

    def signed_role(self) -> str | None:
        db = self._session()
        return resolve_user_role(db, self.workspace, self.authorization) if db is not None else None

    def connection_trust(self) -> ConnectionTrust:
        db = self._session()
        if not self.token or db is None:
            return ConnectionTrust.MISSING
        node = db.execute(select(Node).where(
            Node.token == self.token,
            Node.workspace_id == self.workspace.id,
        )).scalar_one_or_none()
        if node is None:
            return ConnectionTrust.MISSING
        return ConnectionTrust.ROOM if node.scope_channel else ConnectionTrust.WORKSPACE


def verify_workspace_access(
    workspace: Workspace,
    token: Optional[str],
    authorization: Optional[str],
    db: Optional[Session] = None,
    min_role: Optional[str] = None,
) -> bool:
    """Apply the Workspace gate using the current request's session."""
    return allows_workspace(_WorkspaceCredentials(workspace, token, authorization, db), min_role)


def approval_decision_actor(db: Session, workspace: Workspace, token, authorization):
    """Read the reviewer after Approval has locked and checked the pending request."""
    role = resolve_user_role(db, workspace, authorization)
    if role is not None:
        user = resolve_current_user(db, authorization)
        email = user.email if user else "member"
        label = user.display_name if user and user.display_name else email
        return email, label, role
    token_ok = bool(workspace.password_hash and token == workspace.password_hash)
    if token_ok and not workspace.require_login:
        return "token", "Workspace member", "owner"
    return None, None, None


_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)


def workspace_filter(identifier: str):
    """Build a SQLAlchemy filter for Workspace by ID (UUID) or slug.

    Non-UUID strings are only matched against slug to avoid PostgreSQL
    cast errors on the UUID id column.
    """
    if _UUID_RE.match(identifier):
        return (Workspace.id == identifier) | (Workspace.slug == identifier)
    return Workspace.slug == identifier


def resolve_workspace(db: Session, network: str) -> Optional[Workspace]:
    """Resolve workspace by ID or slug."""
    return db.execute(
        select(Workspace).where(workspace_filter(network))
    ).scalar_one_or_none()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _insert_user_or_get_winner(db: Session, candidate: User) -> tuple[User, bool]:
    """Recover a concurrent first-login/invite without rolling back the caller.

    The unique email constraint arbitrates across workers. Only the losing
    insert is rolled back; identity backfills still run on the winning row.
    """
    # begin_nested flushes pending caller writes. Keep that outside the handler
    # so failures in those writes are never mistaken for our insertion race.
    connection = db.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        # SQLite's legacy transaction mode does not BEGIN for SELECT/SAVEPOINT.
        # Releasing a first savepoint must not commit the user behind the caller.
        connection.exec_driver_sql("BEGIN")
    savepoint = db.begin_nested()
    try:
        with savepoint:
            db.add(candidate)
            db.flush()
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        email_conflict = constraint == "uq_users_email" or (
            isinstance(exc.orig, sqlite3.IntegrityError)
            and str(exc.orig) == "UNIQUE constraint failed: users.email"
        )
        if not email_conflict:
            raise
        winner = db.execute(select(User).where(User.email == candidate.email)).scalar_one_or_none()
        if winner is None:
            raise
        return winner, False
    return candidate, True


def get_or_create_user(db: Session, claims: dict) -> Optional[User]:
    """Resolve (or lazily create) the User row for a verified identity.

    Keyed by normalized email. Opportunistically backfills the provider uid /
    display name on an existing row, and stamps last_login_at. Does NOT commit —
    the caller owns the transaction.
    """
    email = (claims.get("email") or "").strip().lower()
    if not email:
        return None
    if email.endswith("@guest.invalid"):
        # Shared-thread guests post under this reserved domain
        # (services/guest_links.py). No sign-in may ever claim one of them.
        return None

    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    verified = bool(claims.get("email_verified"))
    if user is None:
        user = User(
            email=email,
            firebase_uid=claims.get("firebase_uid"),
            apple_sub=claims.get("apple_sub"),
            display_name=claims.get("display_name"),
            avatar_url=claims.get("avatar_url"),
            last_login_at=_now(),
            email_verified_at=_now() if verified else None,
        )
        user, created = _insert_user_or_get_winner(db, user)
        if created:
            return user

    # Backfill identity fields we didn't have yet (never clobber existing).
    if claims.get("firebase_uid") and not user.firebase_uid:
        user.firebase_uid = claims["firebase_uid"]
    if claims.get("apple_sub") and not user.apple_sub:
        user.apple_sub = claims["apple_sub"]
    if claims.get("display_name") and not user.display_name:
        user.display_name = claims["display_name"]
    # Share the verified provider photo as the default across workspaces.
    # A photo explicitly saved in Profile always takes precedence.
    if claims.get("avatar_url") and not user.avatar_url:
        user.avatar_url = claims["avatar_url"]
    # Verification only ever ratchets on: a later unverified token (e.g. the
    # China session path) must not un-verify an address.
    if verified and not user.email_verified_at:
        user.email_verified_at = _now()
    user.last_login_at = _now()
    return user


def resolve_current_user(db: Session, authorization: Optional[str]) -> Optional[User]:
    """Verify the bearer and return the (created/refreshed) User, or None."""
    bearer = identity.extract_bearer(authorization)
    if not bearer:
        return None
    claims = identity.verify_identity_claims(bearer)
    if not claims:
        return None
    return get_or_create_user(db, claims)
