"""Workspace selection and the existing agent-directory projection for the Hub."""

import json
from typing import Optional

from sqlalchemy import select

from app.business.agent_hub import HubError
from app.config import config
from app.models import User, Workspace, WorkspaceMembership
from app.services.hub_auth import acting_authorization

def _data(response):
    """Unwrap a workspace handler's result, raising its error as a HubError."""
    if isinstance(response, dict):
        return response.get("data")
    body = json.loads(response.body or b"{}")
    if response.status_code >= 400 or body.get("code", 0) >= 400:
        raise HubError(body.get("message") or "Request failed", response.status_code if response.status_code >= 400 else body.get("code", 400))
    return body.get("data")


def list_workspaces(db, user: User) -> list[dict]:
    rows = db.execute(
        select(Workspace, WorkspaceMembership.role)
        .join(WorkspaceMembership, WorkspaceMembership.workspace_id == Workspace.id)
        .where(WorkspaceMembership.user_id == user.id, Workspace.status != "deleted")
        .order_by(Workspace.created_at)
    ).all()
    return [{"id": str(ws.id), "slug": ws.slug, "name": ws.name, "role": role} for ws, role in rows]


def resolve_workspace(db, user: User, ref: Optional[str]) -> Workspace:
    """A workspace the person belongs to, by id, slug or name; optional when they have one."""
    options = list_workspaces(db, user)
    if not options:
        raise HubError("You are not a member of any workspace yet. Create one at " + config.FRONTEND_BASE_URL, 404)
    if not ref:
        if len(options) == 1:
            match = options[0]
        else:
            raise HubError("Choose a workspace: " + ", ".join(f"{o['name']} ({o['slug']})" for o in options))
    else:
        needle = ref.strip().lower()
        found = [o for o in options if needle in (o["id"].lower(), (o["slug"] or "").lower(), (o["name"] or "").lower())]
        if not found:
            raise HubError(f"No workspace '{ref}'. Yours: " + ", ".join(f"{o['name']} ({o['slug']})" for o in options), 404)
        match = found[0]
    return db.get(Workspace, match["id"])


def list_agents(db, user: User, workspace: Workspace) -> list[dict]:
    from app.routers.network import discover
    data = _data(discover(network=str(workspace.id), read_at=None, db=db, x_workspace_token=None,
                          authorization=acting_authorization(user)))
    agents = []
    for agent in (data or {}).get("agents", []):
        name = (agent.get("address") or "").removeprefix("openagents:")
        if not name:
            continue
        agents.append({
            "name": name,
            "status": agent.get("status") or "unknown",
            "type": agent.get("agent_type"),
            "description": agent.get("description") or "",
        })
    return agents
