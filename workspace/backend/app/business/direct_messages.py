"""Send a private message or answer an item in a direct conversation."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from app.business.conversations import AppendedMessage, ApprovedTarget, Message, UnitOfWork
from app.business.message_delivery import DeliveryConflict as DeliveryConflict
from app.business.message_delivery import check_delivery_fingerprint, delivery_fingerprint, delivery_id
from app.business.shared_facts import Agents, Messages


NO_RESPONSE = "__no_response__"
# Set by the bot post runtime on a DM a bot starts itself (#190). Read only for a hosted sender, which an HTTP
# post cannot claim to be.
STARTS_DIRECT = "starts_direct"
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
    # [DRIVEN-PORT]: DirectMessageStore.append(message)
    def append(self, message: Message) -> AppendedMessage:
        """Concept: a direct message being saved.
        Contract: stages and flushes the message in the unit of work, stamped with the later of its own
        time and the current time, and returns it with the notices staged for it.
        """


class DirectMessageContext(Protocol):
    # [DRIVEN-PORT]: DirectMessageContext.hosted_sender(message)
    def hosted_sender(self, message: Message) -> bool:
        """Concept: the sender facts and the request gate of a direct message.
        Contract: reports whether the server's hosted runtime entry is posting as the message's source; an
        HTTP event that claims the same address does not count.
        """

    # [DRIVEN-PORT]: DirectMessageContext.answer_wakes(name)
    def answer_wakes(self, name: str) -> bool:
        """Concept: the sender facts and the request gate of a direct message.
        Contract: reports whether a bot's answer wakes the agent: it runs on this server (an active hosted
        configuration) and no person approves the requests it gets. No lock.
        """

    # [DRIVEN-PORT]: DirectMessageContext.session_revoked(message)
    def session_revoked(self, message: Message) -> bool:
        """Concept: the sender facts and the request gate of a direct message.
        Contract: reports, for an agent source, whether the session the message names has been revoked. It
        answers no for any other source. No lock.
        Not guaranteed: that the session stays as read.
        """

    # [DRIVEN-PORT]: DirectMessageContext.guest_person(source)
    def guest_person(self, source: str) -> bool:
        """Concept: the sender facts and the request gate of a direct message.
        Contract: reports whether the source is a guest person.
        """

    # [DRIVEN-PORT]: DirectMessageContext.display_name(message)
    def display_name(self, message: Message) -> str:
        """Concept: the sender facts and the request gate of a direct message.
        Contract: returns the stored display name of the human sender the message names, or an empty
        string.
        """

    # [DRIVEN-PORT]: DirectMessageContext.quiet_agent_pair(source, target)
    def quiet_agent_pair(self, source: str, target: str) -> bool:
        """Concept: the sender facts and the request gate of a direct message.
        Contract: reports whether delivery between the two agents stays quiet.
        """

    # [DRIVEN-PORT]: DirectMessageContext.gate(message, stage_card, after_commit)
    async def gate(self, message: Message, stage_card: Callable[[Message], AppendedMessage],
                   after_commit: Callable[[Callable[[], None]], None]) -> Message:
        """Concept: the sender facts and the request gate of a direct message.
        Contract: applies the request gate to the message on the operation's session: a held request stages
        its card through `stage_card`, with its approval and notification, in the same unit of work. It
        returns the message with the gate's metadata and raises a rejection when the held card's event
        credential is refused.
        Not guaranteed: that the sender's right stays as read.
        """


class DirectDelivery(Protocol):
    # [DRIVEN-PORT]: DirectDelivery.delivery_effect(posted)
    def delivery_effect(self, posted: AppendedMessage) -> Callable[[], None]:
        """Concept: publishing a saved direct message.
        Contract: returns the effect that publishes the saved message with its notices to live subscribers.
        The operation registers it to run after the commit.
        Not guaranteed: that a subscriber receives it.
        """


class DirectNotifications(Protocol):
    # [DRIVEN-PORT]: DirectNotifications.notification_effect(message)
    def notification_effect(self, message: Message) -> Callable[[], None]:
        """Concept: telling a direct message's audience.
        Contract: returns the effect that tells the message's audience through PostAudience `tell`. The
        operation registers it to run after the commit.
        Not guaranteed: that a person is notified; `tell` decides.
        """


class DirectMessagePort(Protocol):
    # [DRIVING-PORT]: DirectMessagePort.send_message(message, key)
    async def send_message(self, message: Message, key: str | None = None) -> DirectPostResult:
        """Use case: D1.1.
        Concept: a private message to a person or an agent.
        Contract: in one unit of work, prepares the message (its recipients, the sender's display name, the
        reply it cites), applies the request gate, saves it and commits; it notifies the audience and
        publishes the message after the commit. It returns the saved message with its notices. With `key`
        it claims the delivery key, and a retry returns the saved message; a retry with a different
        message is refused as a delivery conflict. A reply may cite a message posted between the same two
        addresses outside a room. A DM one agent sends to another names it as the recipient, which wakes it,
        until the loop guard quiets two agents that keep messaging each other with no person in between. An
        answer by a hosted sender to an agent the Workspace does not run, or whose requests a person approves,
        is saved without waking it. It
        refuses an agent's message on a revoked session and a reply to a message that is not of this conversation (DirectMessageRejected). A hosted sender's post
        on a revoked session is saved with the session error marked on it.
        Not guaranteed: notification and publication after the commit.
        """

    # [DRIVING-PORT]: DirectMessagePort.answer(item, reply, key)
    async def answer(self, item: str, reply: Message, key: str | None = None) -> DirectPostResult:
        """Use case: D1.3.
        Concept: an answer to an item in a direct conversation.
        Contract: as `send_message`, with the reply marked as answering `item`.
        """


class DirectMessageStaging(Protocol):
    # [DRIVING-PORT]: DirectMessageStaging.stage_message(message, *, item, approved)
    async def stage_message(self, message: Message, *, item: str | None = None,
                            approved: ApprovedTarget | None = None) -> AppendedMessage:
        """Use case: D1.1.
        Concept: a direct message staged in a caller's transaction.
        Contract: prepares the message as `send_message` does, applies the request gate and stages it; with
        `item` it is marked as answering that item. With `approved` it stages the message for the approved
        agent only, with no preparation and no gate. It opens no unit of work, registers no notification or
        publication, and leaves commit and rollback to the caller.
        Not guaranteed: a commit, or any notification or delivery of the staged message.
        """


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

        if hosted_sender and target.startswith("openagents:") and not metadata.get(STARTS_DIRECT) \
                and not self.context.answer_wakes(target.removeprefix("openagents:")):
            # An answer to a connector agent waits in its inbox. A new message wakes any bot, and an answer
            # goes back to the hosted bot that asked; the run depth and the loop guard end the exchange. A bot
            # whose requests a person approves finds it in the chat: an answer neither asks nor skips approval.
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
