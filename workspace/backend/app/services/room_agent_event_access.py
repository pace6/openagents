"""Read an existing guest-agent credential and restrict its event."""

from app.business.access import scoped_post_fields
from app.models import Node
from app.services.access_model import guest_agent_live as guest_agent_live, scoped_node as scoped_node
from app.services.guest_identity import guest_agent_id as guest_agent_id


def scoped_event_allowed(node: Node, event) -> bool:
    agent = node.scope_agent
    if event.source != f"openagents:{agent}":
        return False
    payload = event.payload or {}
    if event.type in ("network.agent.join", "network.agent.leave", "network.ping"):
        return payload.get("agent_name") == agent
    if event.type == "workspace.message.posted":
        return event.target == f"channel/{node.scope_channel}" and (event.visibility or "") != "direct"
    return False


def sanitize_scoped_post(event) -> None:
    """Make a guest agent's post a plain reply without borrowed identity."""
    if event.type != "workspace.message.posted":
        return
    event.payload, event.metadata = scoped_post_fields(event.payload, event.metadata)
