"""Translate the agent network's control envelope and poll into driving-port calls."""

from openagents.core.onm_mods import EventRejected

from app.business.network_events import AgentCommand, RoomAgentWorkPort, WorkspaceEventPort
from app.mods.auth import AuthMod


_workspace_events: WorkspaceEventPort
_room_work: RoomAgentWorkPort


def bind_network_events(workspace_events: WorkspaceEventPort, room_work: RoomAgentWorkPort, open_scope):
    global _workspace_events, _room_work, _open_scope
    _workspace_events = workspace_events
    _room_work = room_work
    _open_scope = open_scope


def poll_network_events(db, workspace, viewer, request):
    with _open_scope(db, workspace, viewer=viewer):
        return _workspace_events.poll_network_events(request)


async def post_control_event(event, context):
    if await AuthMod().process(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    visibility = getattr(event.visibility, "value", event.visibility)
    command = AgentCommand(
        event.id, event.network, event.source, event.target, event.timestamp,
        event.payload, event.metadata, visibility,
    )
    with _open_scope(context.extra["db"], command.network_id):
        if (command.payload or {}).get("action") == "stop":
            return _room_work.stop_agent_work(command)
        return _workspace_events.submit_agent_command(command)


def stage_agent_command(db, workspace, agent, action, payload):
    with _open_scope(db, workspace, parent_owns_commit=True):
        _workspace_events.stage_agent_command(workspace, agent, action, payload)


def agent_work_stopped(db, workspace, room):
    with _open_scope(db, workspace):
        return _room_work.agent_work_stopped(room)
