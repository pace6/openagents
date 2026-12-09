"""Tell people about a message whose own post effects did not run.

A room post or a direct message tells people from its post effects. Messages
written another way (a virtual-room relay, a copy or request staged by another
operation) come here, with their event snapshot, after their commit.
"""

from app.business.conversations import Message
from app.business.post_audience import PostAudiencePort

_audience: PostAudiencePort


def bind_post_audience(audience: PostAudiencePort):
    global _audience
    _audience = audience


def tell_about_posted(workspace_id, snapshot: dict) -> None:
    """A snapshot's message tells the room and, from an agent, the people it names.

    A person's message that reaches this entry (a routing-choice copy, an
    agent-start request) does not tell the people it names: only a person's
    own post effects do.
    """
    message = Message(str(snapshot["id"]), str(workspace_id), snapshot["type"], snapshot["source"],
                      snapshot["target"], snapshot.get("timestamp"), snapshot.get("payload"),
                      snapshot.get("metadata"), snapshot.get("visibility"))
    _audience.tell(message, person_notices=False)
