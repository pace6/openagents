"""Deliver a committed routing choice: the feed, the poll cache, the chosen agent and the post's audience."""

import logging
from functools import partial

from app.business.conversations import AppendedMessage, Message
from app.business.post_audience import PostAudiencePort
from app.infrastructure.postgres.routing_choice import defer
from app.services.event_delivery import invalidate_poll_cache, publish_message_feed


logger = logging.getLogger(__name__)


class RoutingChoiceDelivery:
    def __init__(self, hosted_agents, audience: PostAudiencePort):
        """`hosted_agents` is the hosted-agent runtime; its `invoke_cloud_agents` is read when delivering."""
        self.hosted_agents = hosted_agents
        self.audience = audience

    def dismissed(self, original: Message) -> None:
        invalidate_poll_cache(original.network_id, original.type)

    def assigned(self, posted: AppendedMessage) -> None:
        message = posted.message
        workspace = message.network_id
        invalidate_poll_cache(workspace, message.type)
        snapshot = {"id": message.id, "type": message.type, "source": message.source, "target": message.target,
                    "payload": message.payload, "metadata": message.metadata, "timestamp": message.timestamp}
        try:
            if posted.notices:
                defer(publish_message_feed, workspace, snapshot, posted.notices)
            else:
                publish_message_feed(workspace, snapshot)
        except Exception:
            logger.exception("routing_choice: could not publish %s", message.id)
        defer(self.hosted_agents.invoke_cloud_agents, workspace, snapshot)
        # The copy makes no person notices; only its room push is decided.
        defer(partial(self.audience.tell, message, person_notices=False))
