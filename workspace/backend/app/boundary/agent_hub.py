"""Translate the Hub REST and MCP entries to Hub and Workspace operations."""

from app.boundary.access import resolve_viewer
from app.boundary.event_posting import (
    EventPostRefused, SendEventRequest, post_http_room_message, post_non_message_event, prepare_event_post,
)
from app.business.agent_hub import AgentHubPort, HubError, MAX_TASK_CHARS as MAX_TASK_CHARS
from app.business.conversations import RoomHidden
from app.config import config
from app.services.agent_hub import (
    _data, list_agents as list_agents, list_workspaces as list_workspaces, resolve_workspace as resolve_workspace,
)
from app.services.hub_auth import acting_authorization


_operation: AgentHubPort


def bind_agent_hub(operation: AgentHubPort, open_scope):
    global _operation, _open_scope
    _operation, _open_scope = operation, open_scope


def _thread_url(workspace, thread):
    return f"{config.FRONTEND_BASE_URL.rstrip('/')}/{workspace.slug or workspace.id}/threads/{thread}"


def _send(db, user, workspace, background_tasks, **fields):
    body = SendEventRequest(network=str(workspace.id), source=f"human:{user.email}", **fields)
    try:
        event, context, preview_url = prepare_event_post(body, db, workspace, None, acting_authorization(user))
    except EventPostRefused as exc:
        raise HubError(str(exc), int(exc.code)) from exc
    if body.type == "network.channel.create":
        response = post_non_message_event(event, context, background_tasks)
    else:
        response = post_http_room_message(event, context, background_tasks, None, preview_url)
    return _data(response) or {}


def _post_task(db, user, workspace, background_tasks, thread, payload):
    _send(db, user, workspace, background_tasks, type="workspace.message.posted", target=f"channel/{thread}",
          payload={**payload, "sender_name": user.display_name or user.email},
          metadata={"hub_client": payload["hub_client"]})


def delegate(db, user, workspace, background_tasks, task, agents=None, title=None, via="API"):
    with _open_scope(db, str(workspace.id)):
        plan = _operation.plan_delegation(user.email, task, tuple(agents or ()), title, via)
    created = _send(db, user, workspace, background_tasks, type="network.channel.create", target="core",
                    payload={"sender_id": user.email, **plan.room})
    thread = (created.get("metadata") or {}).get("channel_name")
    if not thread:
        raise HubError("The thread could not be created", 500)
    _post_task(db, user, workspace, background_tasks, thread, plan.payload)
    return {
        "workspace": workspace.slug or str(workspace.id), "thread": thread, "url": _thread_url(workspace, thread),
        "agents": list(plan.agents), "offline_agents": list(plan.offline_agents), "note": plan.note,
    }


def reply(db, user, workspace, background_tasks, thread, content, agents=None, via="API"):
    with _open_scope(db, str(workspace.id)):
        plan = _operation.plan_reply(user.email, thread, content, tuple(agents or ()), via)
    _post_task(db, user, workspace, background_tasks, plan.thread, plan.payload)
    return {"workspace": workspace.slug or str(workspace.id), "thread": thread,
            "url": _thread_url(workspace, thread), "posted": True}


def check_thread(db, user, workspace, thread, limit=20):
    viewer = resolve_viewer(db, workspace, None, acting_authorization(user))
    try:
        with _open_scope(db, str(workspace.id), viewer=viewer):
            state = _operation.check_thread(viewer, thread, limit)
    except RoomHidden as exc:
        raise HubError(str(exc), 403) from exc
    messages = [{
        "id": message.id, "from": message.sender, "kind": message.kind, "type": message.type,
        "content": message.content, "attachments": list(message.attachments), "time": message.time,
    } for message in state.messages]
    return {"workspace": workspace.slug or str(workspace.id), "thread": state.thread, "title": state.title,
            "url": _thread_url(workspace, state.thread), "state": state.state, "messages": messages}


def list_threads(db, user, workspace, limit=20):
    with _open_scope(db, str(workspace.id)):
        rooms = _operation.list_threads(user.email, limit)
    return [{"thread": room.thread, "title": room.title, "url": _thread_url(workspace, room.thread),
             "created_at": room.created_at.isoformat() if room.created_at else None} for room in rooms]
