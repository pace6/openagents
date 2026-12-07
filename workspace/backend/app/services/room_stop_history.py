"""Event history used by the Room Stop rule."""

from app.business.network_events import CONTROL_EVENT
from app.business.room_post_rules import agent_work_stopped
from app.services.event_store import (
    Channel, EventMatch, EventStore, Like, Order, Projection, Service, Since, WorkspaceEvents,
)


class PostgresStopHistory:
    def __init__(self, store):
        self.store = store

    def latest_human_post_at(self, room):
        return self.store.latest_timestamp(
            Channel(room), EventMatch(type="workspace.message.posted", source=Like("human:%")),
        )

    def commands_after(self, timestamp, limit):
        return self.store.read_events(
            WorkspaceEvents(), Since(timestamp, limit, Order.NEWEST_BY_TIME, inclusive=False),
            EventMatch(type=CONTROL_EVENT), Projection.PAYLOAD,
        )


def is_room_stopped(db, workspace, channel) -> bool:
    """True when a user pressed Stop in this channel more recently than the
    last human message in it.

    Killing the agents' processes stops the work in flight but not the
    thread. In a multi-agent channel the router hands one agent's message to
    another, so an agent that was still finishing its post when the stop
    landed wakes the stopped one straight back up — which is what "Stop only
    works on the second press" looked like from the outside. By the second
    press the other agent is dead too and there is nobody left to do the
    waking.

    So a stop rests the thread's agent-to-agent turn-taking until a human
    speaks again. A human message is the only thing that lifts it, which is
    what the button means to the person pressing it.
    """
    return agent_work_stopped(PostgresStopHistory(EventStore(db, str(workspace.id), Service())), channel.name)
