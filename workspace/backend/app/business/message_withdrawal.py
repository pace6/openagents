"""Empty a message that is taken back, and the excerpts that cite it."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from uuid import uuid4

from app.business.conversations import LINK_PREVIEW, LINK_PREVIEW_PENDING, ConversationMessages, Message, UnitOfWork

# A bot can put its own text in any field, so only what the Workspace follows the conversation by is kept.
BOT_PAYLOAD_KEPT = ("message_type", "sender_type", "sender_name", "sender_display_name")
BOT_METADATA_KEPT = (
    "target_agents", "in_reply_to", "status_kind", "session_id", "cloud_agent_depth", "requester_email",
    "hosted_agent_id", "client_key", "_delivery_hash", "imported_from_event_id", "forked_from_event_id",
)
ORCHESTRATION_KEPT = ("root_id", "step", "action")


@dataclass(frozen=True)
class Recalled:
    message_id: str


@dataclass(frozen=True)
class Withdrawal:
    message: Message
    replies: tuple[Message, ...]
    notice: Message


def withdraw_message(message: Message, replies: tuple[Message, ...], by: str, at: int) -> Withdrawal:
    """Empties the message and the quotes of it in the replies, and makes the notice that readers get.
    `by` is the address of the person who takes it back."""
    empty = _empty_bot_message if message.source.startswith("openagents:") else _empty_person_message
    payload, metadata = empty(message)
    metadata.update(recalled=True, recalled_at=at)
    if by != message.source:
        metadata["recalled_by"] = by
    return Withdrawal(
        replace(message, payload={**payload, "content": ""}, metadata=metadata),
        tuple(replace(reply, metadata={**reply.metadata, "reply_to": {
            **reply.metadata["reply_to"], "content": "", "recalled": True,
        }}) for reply in replies),
        Message(str(uuid4()), message.network_id, "workspace.message.recalled", by, message.target, at,
                {"message_type": "recall", "recalled_message_id": message.id},
                {"target_agents": ["__no_response__"]}, message.visibility),
    )


def _empty_person_message(message: Message) -> tuple[dict, dict]:
    payload = {key: value for key, value in (message.payload or {}).items()
               if key not in ("content", "attachments", "reply_to")}
    metadata = {key: value for key, value in (message.metadata or {}).items()
                if key not in ("reply_to", LINK_PREVIEW_PENDING, LINK_PREVIEW)}
    if metadata.get("routing_choice"):
        metadata["routing_choice"] = {**metadata["routing_choice"], "status": "dismissed"}
    return payload, metadata


def _empty_bot_message(message: Message) -> tuple[dict, dict]:
    payload = _keep(message.payload, BOT_PAYLOAD_KEPT)
    metadata = _keep(message.metadata, BOT_METADATA_KEPT)
    orchestration = (message.metadata or {}).get("orchestration")
    if isinstance(orchestration, dict):
        metadata["orchestration"] = _keep(orchestration, ORCHESTRATION_KEPT)
    return payload, metadata


def _keep(values: dict | None, keys: tuple[str, ...]) -> dict:
    return {key: value for key, value in (values or {}).items() if key in keys}


class MessageWithdrawals:
    """Saves a withdrawal in the caller's unit of work."""

    def __init__(self, work: UnitOfWork, messages: ConversationMessages, publish: Callable[[Message], None]):
        self.work = work
        self.messages = messages
        self.publish = publish

    def save_withdrawal(self, withdrawal: Withdrawal) -> Recalled:
        """Stages the emptied messages and the notice, and publishes the notice after the commit. The caller
        owns commit and rollback."""
        self.messages.rewrite((withdrawal.message,))
        if withdrawal.replies:
            self.messages.rewrite(withdrawal.replies)
        self.messages.append_history(withdrawal.notice)
        self.work.after_commit(lambda: self.publish(withdrawal.notice))
        return Recalled(withdrawal.message.id)
