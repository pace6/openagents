"""Shared resource policy for a bot acting in a Workspace."""

from typing import Optional

from app.services.access_model import Principal, agent_usable_by, explain, resource_for_file, resource_for_knowledge


def bot_resource_access(db, workspace_id: str, agent_name: str, owner_email: Optional[str], resource_for=resource_for_knowledge):
    """(the bot as a principal, a check `entry, right -> may it`), with the narrowing above.

    `resource_for` makes the check for another kind of thing (bot_files: a file in Files)."""
    wid = str(workspace_id)
    bot = Principal("agent", agent_name=agent_name, owner_email=(owner_email or "").strip().lower() or None, workspace_id=wid)
    usable = agent_usable_by(db, wid, [agent_name]).get(agent_name) or {}
    shared = bool(usable.get("everyone") or usable.get("groups") or usable.get("people") or usable.get("agents"))

    def may(entry, right: str) -> bool:
        why = explain(db, bot, resource_for(entry), right, wid)
        return why.allowed and not (shared and why.reason == "inherited_from_owner")

    return bot, may


def bot_file_access(db, cfg, owner_email: Optional[str]):
    return bot_resource_access(db, str(cfg.workspace_id), cfg.agent_name, owner_email, resource_for=resource_for_file)
