"""Answer a private assistant note through the owner's direct chat."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Protocol

from app.business.assistant_notes import AssistantNoteRefused
from app.business.bot_posts import is_no_reply
from app.business.conversations import AppendedMessage, AssistantNotes, Message, UnitOfWork
from app.business.direct_messages import DirectMessageContext, DirectMessageReceipt, NO_RESPONSE
from app.business.files import FilesPort
from app.business.message_delivery import DeliveryConflict, check_delivery_fingerprint, delivery_fingerprint, delivery_id
from app.business.shared_facts import Messages


@dataclass(frozen=True)
class ConnectorReply:
    message: Message


@dataclass(frozen=True)
class HostedReply:
    message: Message
    only_if_unanswered: bool


@dataclass(frozen=True)
class AnswerId:
    id: str


@dataclass(frozen=True)
class SilentAnswerReceipt:
    id: str
    fingerprint: str | None


@dataclass(frozen=True)
class FinishedAssistantAnswer:
    message: Message
    failed: bool


AssistantAnswerResult = AppendedMessage | DirectMessageReceipt | AnswerId


class AssistantAnswerPort(Protocol):
    # [DRIVING-PORT]: AssistantAnswerPort.answer(agent, item, reply, key)
    async def answer(self, agent: str, item: str, reply: ConnectorReply | HostedReply,
                     key: str | None = None) -> AssistantAnswerResult:
        """Use case: D3.3.
        Concept: an assistant's answer to a note its owner handed it.
        Contract: in one unit of work, locks the note of the private room `item` addressed to the agent and
        stages the reply as a direct message to the note's owner that cites the note, commits, and then
        records the answer on the note. It returns the saved message. A silent reply, or a reply that is
        not chat (thinking, status, todos, artifact, approval), saves no message: it refreshes the note,
        records a silent reply's keyed receipt, and returns the reply's id. A hosted reply marked
        only-if-unanswered returns its id and saves nothing when the note is already answered. A progress
        post refreshes the note. A connector reply's session is checked before its key is claimed. With
        `key` it claims the delivery key, and a retry returns the saved message or the saved receipt's id,
        even after the note expired; a retry with a different message is refused as a delivery conflict. A
        reply with no saved receipt must name a live note addressed to the agent. A real answer checks the
        owner's access to its attachments, then the note's expiry again, before it stages the message. It refuses a reply that is not a
        posted message from the agent's own address (403), a connector reply on a revoked session (401), a
        note that is gone or expired (410) and an attachment the owner cannot open (403).
        Not guaranteed: that the answer is recorded on the note when the process stops after the commit.
        """


class AssistantAnswers:
    def __init__(self, work: UnitOfWork, notes: AssistantNotes, messages: Messages,
                 context: DirectMessageContext, files: FilesPort,
                 stage_dm: Callable[[Message, str], Awaitable[AppendedMessage]], clock: Callable[[], int]):
        self.work = work
        self.notes = notes
        self.messages = messages
        self.context = context
        self.files = files
        self.stage_dm = stage_dm
        self.clock = clock

    async def answer(self, agent: str, item: str, reply: ConnectorReply | HostedReply,
                     key: str | None = None) -> AssistantAnswerResult:
        message = reply.message
        connector = isinstance(reply, ConnectorReply)
        actor_source = f"openagents:{agent}"
        source = message.source.strip() if connector else message.source
        if message.type != "workspace.message.posted" or source != actor_source:
            raise AssistantNoteRefused(403, "Reserved room name")
        self.work.open()
        try:
            if connector and self.context.session_revoked(replace(message, source=actor_source)):
                raise AssistantNoteRefused(401, "session_revoked: another client is now running as this agent")
            fingerprint = None
            if key:
                fingerprint = delivery_fingerprint(message)
                message = replace(message, id=delivery_id(message.network_id, message.source, key))
                self.messages.claim_key(message.source, key)
                saved = self.messages.get(message.id)
                if saved is not None:
                    check_delivery_fingerprint(saved.metadata, fingerprint)
                    self.work.rollback()
                    return DirectMessageReceipt(saved)
                message = replace(message, metadata={**(message.metadata or {}), "_delivery_hash": fingerprint})
            if not message.source.startswith("openagents:"):
                raise AssistantNoteRefused(403, "Reserved room name")
            bot = message.source.removeprefix("openagents:")
            if fingerprint is not None:
                receipt = self.notes.receipt(item, bot, message.id)
                if receipt is not None:
                    if receipt.fingerprint != fingerprint:
                        raise DeliveryConflict("Idempotency key already used for a different message")
                    self.work.rollback()
                    return AnswerId(message.id)
            note = self.notes.note(item, bot, lock=True)
            if note is None:
                raise AssistantNoteRefused(410, "Room no longer exists")
            if isinstance(reply, HostedReply) and reply.only_if_unanswered and self.notes.answered(note):
                self.work.rollback()
                return AnswerId(message.id)
            payload = message.payload or {}
            attachments = payload.get("attachments") or []
            silent = is_no_reply(payload.get("content")) and not attachments
            kind = payload.get("message_type") or "chat"
            if silent or kind in ("thinking", "status", "todos", "artifact", "approval"):
                receipt = SilentAnswerReceipt(message.id, fingerprint) if silent else None
                if not self.notes.touch(note, receipt=receipt):
                    raise AssistantNoteRefused(410, "Room no longer exists")
                self.work.commit()
                return AnswerId(message.id)
            if not self.files.recipient_reads(note.owner, attachments):
                raise AssistantNoteRefused(403, "The recipient cannot open an attachment")
            if note.expires <= self.clock():
                raise AssistantNoteRefused(410, "Room no longer exists")
            metadata = {key: value for key, value in (message.metadata or {}).items()
                        if key in ("_delivery_hash", "status_kind", "model")}
            outgoing = replace(message, target=f"human:{note.owner}", visibility="direct",
                               metadata={**metadata, "target_agents": [NO_RESPONSE], "in_reply_to": note.id})
            posted = await self.stage_dm(outgoing, note.id)
            self.work.write()
            saved = posted.message
            failed = note.confirm_on_completion and (saved.metadata or {}).get("status_kind") in ("failed", "error")
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        self.notes.finish(note, FinishedAssistantAnswer(saved, failed))
        return posted
