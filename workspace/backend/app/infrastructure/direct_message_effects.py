"""Bind the commit-scoped effects that belong to a message entry path."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from app.business.conversations import AppendedMessage, Message
from app.services.event_delivery import event_payload


@dataclass(frozen=True)
class DirectPostEffects:
    notify_snapshot: Callable[..., None]
    publish_snapshot: Callable[..., None]

    def notification_effect(self, message: Message) -> Callable[[], None]:
        return partial(self.notify_snapshot, message.network_id, event_payload(message))

    def delivery_effect(self, posted: AppendedMessage) -> Callable[[], None]:
        message = posted.message
        return partial(self.publish_snapshot, message.network_id, event_payload(message), posted.notices)
