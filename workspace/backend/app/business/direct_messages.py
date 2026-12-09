"""Send a private message or answer an item in a direct conversation."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from app.business.conversations import AppendedMessage, ApprovedTarget, Message, UnitOfWork
from app.business.message_delivery import DeliveryConflict as DeliveryConflict
from app.business.message_delivery import check_delivery_fingerprint, delivery_fingerprint, delivery_id
from app.business.shared_facts import Agents, Messages


NO_RESPONSE = "__no_response__"
SESSION_REVOKED = "session_revoked: another client is now running as this agent"
COMPLETED_STATUS_KINDS = frozenset({"completed", "complete", "succeeded", "success", "finished"})
FAILED_STATUS_KINDS = frozenset({"failed", "error", "errored", "cancelled", "canceled"})
PRIVATE_METADATA = (
    "recalled", "recalled_at", "recalled_message_id", "routing_assignment", "assistant_agents",
    "routing_choice", "routing_decision", "orchestration", "orchestration_state",
    "thread_agent_instructions",
)


def structured_status_kind(payload, metadata):
    for container in (payload, metadata):
        if isinstance(container, dict) and (kind := container.get("status_kind")):
            return str(kind).strip().lower()
    return ""


def is_failure_report(event) -> bool:
    payload = event.payload or {}
    return (structured_status_kind(payload, event.metadata) in FAILED_STATUS_KINDS
            or payload.get("message_type") == "error")


def dm_session_id(source: str, target: str) -> str:
    return "dm:" + ",".join(sorted((source, target)))


def reply_citation(original: Message, thread_id: str) -> dict:
    payload = original.payload or {}
    text = str(payload.get("content") or "")
    if not text:
        text = ", ".join(str(a.get("filename") or "") for a in payload.get("attachments", []) if isinstance(a, dict))
    return {
        "message_id": original.id,
        "sender_name": payload.get("sender_name") or original.source.split(":", 1)[-1],
        "sender_address": original.source,
        "content": text[:500],
        "recalled": bool((original.metadata or {}).get("recalled")),
        "thread_id": thread_id,
    }


class DirectMessageRejected(ValueError):
    pass


@dataclass(frozen=True)
class DirectMessageReceipt:
    message: Message


DirectPostResult = AppendedMessage | DirectMessageReceipt


class DirectMessageStore(Messages, Protocol):
    def append(self, message: Message) -> AppendedMessage: ...


class DirectMessageContext(Protocol):
    def hosted_sender(self, message: Message) -> bool: ...

    def session_revoked(self, message: Message) -> bool: ...

    def guest_person(self, source: str) -> bool: ...

    def display_name(self, message: Message) -> str: ...

    def quiet_agent_pair(self, source: str, target: str) -> bool: ...

    async def gate(self, message: Message, stage_card: Callable[[Message], AppendedMessage],
                   after_commit: Callable[[Callable[[], None]], None]) -> Message: ...


class DirectDelivery(Protocol):
    def delivery_effect(self, posted: AppendedMessage) -> Callable[[], None]: ...


class DirectNotifications(Protocol):
    def notification_effect(self, message: Message) -> Callable[[], None]: ...


class DirectMessagePort(Protocol):
    async def send_message(self, message: Message, key: str | None = None) -> DirectPostResult: ...

    async def answer(self, item: str, reply: Message, key: str | None = None) -> DirectPostResult: ...


class DirectMessageStaging(Protocol):
    async def stage_message(self, message: Message, *, item: str | None = None,
                            approved: ApprovedTarget | None = None) -> AppendedMessage: ...


class DirectMessages:
    def __init__(self, work: UnitOfWork, messages: DirectMessageStore, context: DirectMessageContext,
                 delivery: DirectDelivery, notifications: DirectNotifications, agents: Agents):
        self.work = work
        self.messages = messages
        self.context = context
        self.delivery = delivery
        self.notifications = notifications
        self.agents = agents

    async def send_message(self, message: Message, key: str | None = None) -> DirectPostResult:
        return await self._post(message, key)

    async def answer(self, item: str, reply: Message, key: str | None = None) -> DirectPostResult:
        return await self._post(replace(reply, metadata={**(reply.metadata or {}), "in_reply_to": item}), key)

    async def stage_message(self, message: Message, *, item: str | None = None,
                            approved: ApprovedTarget | None = None) -> AppendedMessage:
        if approved is not None:
            metadata = {**(message.metadata or {}), "target_agents": [approved.agent]}
            metadata.pop("thread_agent_instructions", None)
            return self.messages.append(replace(message, metadata=metadata))
        if item:
            message = replace(message, metadata={**(message.metadata or {}), "in_reply_to": item})
        return await self._save(message, supported_ingress=False)

    async def _post(self, message, key):
        self.work.open()
        try:
            if key:
                if self.context.session_revoked(message):
                    raise DirectMessageRejected(SESSION_REVOKED)
                message_id = delivery_id(message.network_id, message.source, key)
                fingerprint = delivery_fingerprint(message)
                existing = self.messages.get(message_id)
                if existing is None:
                    # Serialize at the write boundary and return the winner on retry.
                    self.messages.claim_key(message.source, key)
                    existing = self.messages.get(message_id)
                if existing is not None:
                    check_delivery_fingerprint(existing.metadata, fingerprint)
                    self.work.rollback()
                    return DirectMessageReceipt(existing)
                message = replace(message, id=message_id, metadata={
                    **(message.metadata or {}), "_delivery_hash": fingerprint,
                })

            posted = await self._save(message, supported_ingress=True)
            self.work.commit()
            return posted
        except Exception:
            self.work.rollback()
            raise

    async def _save(self, message: Message, *, supported_ingress: bool) -> AppendedMessage:
        hosted_sender = self.context.hosted_sender(message)
        message = self._prepare(message, hosted_sender=hosted_sender)
        message = await self.context.gate(message, self.messages.append, self.work.after_commit)
        posted = self.messages.append(message)
        if supported_ingress:
            if not hosted_sender and (message.metadata or {}).get("session_error") == "session_revoked":
                raise DirectMessageRejected(SESSION_REVOKED)
            self.work.after_commit(self.notifications.notification_effect(posted.message))
            self.work.after_commit(self.delivery.delivery_effect(posted))
        return posted

    def _prepare(self, message, *, hosted_sender):
        metadata = {k: v for k, v in (message.metadata or {}).items() if k not in PRIVATE_METADATA}
        message = replace(message, metadata=metadata)
        payload = message.payload or {}
        kind = payload.get("message_type", "chat")
        source, target = message.source, message.target
        agent = source.startswith("openagents:")
        person = source.startswith("human:")

        if hosted_sender and target.startswith("openagents:"):
            metadata["target_agents"] = [NO_RESPONSE]
        if agent and self.context.session_revoked(message):
            metadata["session_error"] = "session_revoked"
            return message
        if agent:
            sender = self.agents.agent(source.removeprefix("openagents:"))
            if sender is not None and sender.guest:
                metadata["target_agents"] = [NO_RESPONSE]
                return message
        if kind in ("thinking", "status", "todos", "approval", "artifact"):
            if person and not metadata.get("target_agents"):
                metadata["target_agents"] = [NO_RESPONSE]
            return message
        if metadata.get("share_hold") and self.context.guest_person(source):
            metadata["target_agents"] = [NO_RESPONSE]
            return message
        if agent and (kind == "error" or structured_status_kind(payload, metadata) in FAILED_STATUS_KINDS):
            metadata["target_agents"] = [NO_RESPONSE]
            return message

        if person:
            name = self.context.display_name(message)
            if name and isinstance(message.payload, dict):
                message = replace(message, payload={**message.payload, "sender_display_name": name})
            self._attach_reply(message)
        elif not agent:
            return message

        if not metadata.get("target_agents"):
            if target.startswith("openagents:"):
                metadata["target_agents"] = [target.removeprefix("openagents:")]
            elif target.startswith("human:"):
                metadata["target_agents"] = [NO_RESPONSE]
        if (kind or "chat") == "chat" and agent and target.startswith("openagents:"):
            if self.context.quiet_agent_pair(source, target):
                metadata["target_agents"] = [NO_RESPONSE]
                metadata["loop_guard"] = "agent_dm"
        return message

    def _attach_reply(self, message):
        message.metadata.pop("reply_to", None)
        reference = (message.payload or {}).get("reply_to")
        if not reference:
            return
        if not isinstance(reference, str):
            raise DirectMessageRejected("invalid_reply")
        original = self.messages.get(reference)
        if (original is None or original.type != "workspace.message.posted" or original.target.startswith("channel/")
                or {original.source, original.target} != {message.source, message.target}):
            raise DirectMessageRejected("reply_message_unavailable")
        message.metadata["reply_to"] = reply_citation(original, dm_session_id(original.source, original.target))
        message.metadata["in_reply_to"] = original.id
