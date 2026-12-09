"""Choose an agent for a pending routing choice in the request's session."""

import asyncio

from app.business.routing_choice import ChoiceRequest, RoutingChoicePort

_choices: tuple[RoutingChoicePort, object, object]


def bind_routing_choice(operation: RoutingChoicePort, open_scope, schedule):
    global _choices
    _choices = (operation, open_scope, schedule)


def resolve_routing_choice(db, workspace_id, person, message_id, agent, *, reclassify, token, bearer, defer) -> dict:
    """The signed-in `person` (a principal with an email) assigns `agent`, or dismisses the choice when None."""
    operation, open_scope, schedule = _choices
    request = ChoiceRequest(str(workspace_id), person.email.lower(), message_id, agent, reclassify)
    with open_scope(db, workspace_id, person=person, token=token, bearer=bearer, defer=defer, schedule=schedule):
        return asyncio.run(operation.resolve(request))
