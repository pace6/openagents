"""Translate Workspace records, commands and polls into driving-port calls."""

from openagents.core.onm_mods import EventRejected

from app.boundary.event_access import authorize_event
from app.business.network_events import (
    AgentCommand, MessagePostingRequired, OpaqueEventEnvelope, PersonPresence, PersonPresenceKind, RoomAgentWorkPort, WorkspaceEventPort,
)


_workspace_events: WorkspaceEventPort
_room_work: RoomAgentWorkPort
PERSON_PRESENCE_EVENTS = frozenset(PersonPresenceKind)


def bind_network_events(workspace_events: WorkspaceEventPort, room_work: RoomAgentWorkPort, open_scope):
    global _workspace_events, _room_work, _open_scope
    _workspace_events = workspace_events
    _room_work = room_work
    _open_scope = open_scope


def poll_network_events(db, workspace, viewer, request):
    with _open_scope(db, workspace, viewer=viewer):
        return _workspace_events.poll_network_events(request)


def is_room_stopped(db, workspace_id, room):
    with _open_scope(db, workspace_id):
        return _room_work.is_room_stopped(room)


def record_network_event(event, context):
    """The entry of a person's browser presence and of an open-ended event. It accepts the shared
    Workspace credential, an unscoped connection credential of the same Workspace, a member-or-higher
    sign-in, or no credential when the Workspace has no shared credential and does not require sign-in. It
    refuses a viewer sign-in and a room-scoped credential alone, which authorizes only its own agent's
    join, heartbeat, leave and posts in its own room. A refusal answers 401 "rejected by guard".
    """
    if authorize_event(event, context) is None:
        raise EventRejected("auth", "rejected by guard")
    visibility = getattr(event.visibility, "value", event.visibility)
    with _open_scope(context.extra["db"], event.network):
        if event.type in PERSON_PRESENCE_EVENTS:
            presence = PersonPresence(event.id, event.network, PersonPresenceKind(event.type), event.source,
                                      event.target, event.timestamp, event.payload, event.metadata, visibility)
            return _workspace_events.record_person_presence(presence)
        envelope = OpaqueEventEnvelope(event.id, event.network, event.type, event.target,
                                       event.timestamp, event.payload, event.metadata, visibility)
        try:
            return _workspace_events.record_network_event(event.source, envelope)
        except MessagePostingRequired as exc:
            raise EventRejected("workspace_mod", str(exc)) from exc


async def post_control_event(event, context):
    if authorize_event(event, context) is None:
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
