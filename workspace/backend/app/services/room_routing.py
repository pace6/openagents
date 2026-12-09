"""Compatibility entry for deferred routing until the Room follow-up moves."""


def bind_routing_adapter(adapter):
    global _open_routing
    _open_routing = adapter


async def route_with_llm(channel, new_event, db, workspace, workflow_instruction=None,
                         allow_human_stop=False, allowed_agents=None, *, projected_person=None):
    from app.business.room_recipient_selection import RoutingPerson

    room, selection = _open_routing(channel, db, workspace.id)
    projected = RoutingPerson(*projected_person) if projected_person else None
    return await selection.route(room, new_event, workflow_instruction=workflow_instruction,
                                 human_stop=allow_human_stop, allowed=allowed_agents, projected=projected)
