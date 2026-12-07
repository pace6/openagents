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
