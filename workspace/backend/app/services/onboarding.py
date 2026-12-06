"""Provision a person's first Workspace and its onboarding assistant."""

import logging
import secrets

from sqlalchemy.orm import Session

from app.models import User, Workspace, WorkspaceMembership


logger = logging.getLogger(__name__)


def provision_workspace(db: Session, user: User, name: str = "My Workspace") -> Workspace:
    """Create a fresh empty workspace owned by `user` (Overleaf-style first-run).

    Mirrors the agent-less path of POST /v1/workspaces: a slug + token + owner,
    no seeded channels or agents. Keeps a workspace token so agents and legacy
    clients can still attach. Does NOT commit — the caller owns the transaction.
    """
    ws = Workspace(
        slug=secrets.token_hex(4),
        name=name,
        creator_email=user.email,
        password_hash=secrets.token_urlsafe(32),
        # Identity-created workspace → enforced login by default (v1.0). The
        # kept token still lets agents/legacy clients attach.
        require_login=True,
        # Marks the first-run workspace nobody asked for, so the app can say so
        # and prefer a workspace the user was invited to while this one is empty.
        settings={"auto_provisioned": True},
        status="active",
    )
    db.add(ws)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=ws.id, user_id=user.id, role="owner"))

    # Auto-provision the built-in Yumi onboarding assistant, same as
    # POST /v1/workspaces — a first workspace without any agent is a dead end
    # (especially on mobile, where the launcher can't be installed). Never let
    # this block workspace creation.
    try:
        from app.services.yumi import provision_yumi, seed_welcome_thread
        if provision_yumi(db, ws):
            seed_welcome_thread(db, ws)
    except Exception:
        logger.warning("provision_workspace: failed to provision Yumi", exc_info=True)
    return ws
