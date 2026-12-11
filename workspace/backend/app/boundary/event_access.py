"""Authorize writes made through the Workspace event wire format."""

import logging

logger = logging.getLogger(__name__)


def authorize_event(event, context):
    from app.access import verify_workspace_access

    workspace = context.extra.get("workspace")
    token = context.extra.get("token")
    bearer_token = context.extra.get("bearer_token")
    if not workspace:
        logger.warning("auth: no workspace in context, rejecting event")
        return None

    db = getattr(context, "db", None) or context.extra.get("db")
    authorization = f"Bearer {bearer_token}" if bearer_token else None
    if db is not None and _removed_agent(db, workspace.id, getattr(event, "source", None)):
        # A machine's credential outlives one agent on it: the team removed this agent, so whatever still
        # runs it (an old connector on a Mac) may not speak as it.
        logger.warning("auth: rejected event from removed agent %s in workspace %s", event.source, workspace.id)
        return None
    if verify_workspace_access(workspace, token, authorization, db=db, min_role="member"):
        event.network = str(workspace.id)
        return event

    # A jam's limited connection only acts in its own room as its own agent.
    if token and not bearer_token and db is not None:
        from app.services.room_agents import sanitize_scoped_post, scoped_event_allowed, scoped_node

        node = scoped_node(db, workspace.id, token)
        if node is not None and scoped_event_allowed(node, event):
            sanitize_scoped_post(event)
            event.network = str(workspace.id)
            return event

    logger.warning("auth: rejected unauthorized/insufficient-role event for workspace %s", workspace.id)
    return None


def _removed_agent(db, workspace_id, source) -> bool:
    from app.models import WorkspaceMember
    from app.services.access_model import agent_name_from_source

    name = agent_name_from_source(source)
    if not name:
        return False
    member = db.get(WorkspaceMember, (str(workspace_id), name))
    return member is not None and member.status == "removed"
