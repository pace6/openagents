"""Withdraw an unassigned message and redact the excerpts that cite it."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import uuid4

from app.business.access import Principal
from app.business.conversations import LINK_PREVIEW, LINK_PREVIEW_PENDING, ConversationMessages, Message, UnitOfWork
from app.business.shared_facts import Access, Rooms


class RecallRefused(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Recalled:
    message_id: str


class RecallFacts(Protocol):
    # [DRIVEN-PORT]: RecallFacts.work_started(message_id)
    def work_started(self, message_id: str) -> bool:
        """Concept: whether a message has started agent work.
        Contract: reports an approval the message triggered or an agent reply to it, in the Workspace. No
        lock.
        Not guaranteed: that agent work cannot start after the read.
        """


class MessageRecallPort(Protocol):
    # [DRIVING-PORT]: MessageRecallPort.recall_message(viewer, message_id)
    def recall_message(self, viewer: Principal, message_id: str) -> Recalled:
        """Use case: R3.3.
        Concept: a person's own message, withdrawn.
        Contract: in one unit of work, locks the message, empties its content and attachments, marks it
        recalled, redacts the excerpts of the replies that cite it, appends a recall notice to the history
        and commits; the notice is published after the commit. A message already recalled returns with
        nothing changed. It refuses a viewer who is not the signed-in sender (403), a room the viewer may
        not see (403), and a message that is not plain chat, is assigned to an agent, has an approval, or
        has already started agent work (409).
        Not guaranteed: the publication after the commit.
        """


class MessageRecall:
    def __init__(self, work: UnitOfWork, messages: ConversationMessages, rooms: Rooms, access: Access, facts: RecallFacts,
                 publish: Callable[[Message], None], clock: Callable[[], int]):
        self.work = work
        self.messages = messages
        self.rooms = rooms
        self.access = access
        self.facts = facts
        self.publish = publish
        self.clock = clock

    def recall_message(self, viewer: Principal, message_id: str) -> Recalled:
        if viewer.kind != "human" or not viewer.email:
            raise RecallRefused(403, "Sign in as the message sender")
        self.work.open()
        try:
            original = self.messages.get(message_id, lock=True)
            if (original is None or original.type != "workspace.message.posted"
                    or original.source.lower() != f"human:{viewer.email.lower()}"):
                raise RecallRefused(403, "Only the sender can recall this message")
            if original.target.startswith("channel/"):
                room = self.rooms.room(original.target.removeprefix("channel/"))
                if room is None or not self.access.can_view_room(viewer, room):
                    raise RecallRefused(403, "No access to this thread")
            metadata = dict(original.metadata or {})
            if metadata.get("recalled"):
                return Recalled(original.id)
            choice = metadata.get("routing_choice") or {}
            if ((original.payload or {}).get("message_type", "chat") != "chat"
                    or metadata.get("target_agents") != ["__no_response__"]
                    or metadata.get("routing_assignment") or metadata.get("approval_id")
                    or choice.get("status") == "assigned"):
                raise RecallRefused(409, "Messages assigned to an agent cannot be recalled")
            if self.facts.work_started(original.id):
                raise RecallRefused(409, "This message has already started agent work")
            metadata.update(recalled=True, recalled_at=self.clock())
            for key in ("reply_to", LINK_PREVIEW_PENDING, LINK_PREVIEW):
                metadata.pop(key, None)
            if choice:
                metadata["routing_choice"] = {**choice, "status": "dismissed"}
            payload = {key: value for key, value in (original.payload or {}).items()
                       if key not in ("content", "attachments", "reply_to")}
            payload["content"] = ""
            self.messages.rewrite((replace(original, payload=payload, metadata=metadata),))
            replies = tuple(
                replace(reply, metadata={**reply.metadata, "reply_to": {
                    **reply.metadata["reply_to"], "content": "", "recalled": True,
                }})
                for reply in self.messages.citing(original.id)
            )
            if replies:
                self.messages.rewrite(replies)
            notice = Message(
                str(uuid4()), original.network_id, "workspace.message.recalled", original.source, original.target,
                self.clock(), {"message_type": "recall", "recalled_message_id": original.id},
                {"target_agents": ["__no_response__"]}, original.visibility,
            )
            self.messages.append_history(notice)
            self.work.after_commit(lambda: self.publish(notice))
            self.work.commit()
            return Recalled(original.id)
        except Exception:
            self.work.rollback()
            raise
