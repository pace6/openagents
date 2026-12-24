"""A person deletes a message their own bot posted in a room."""

from collections.abc import Callable
from typing import Protocol

from app.business.access import Principal, normalized_email
from app.business.approvals import ApprovalWithdrawalStaging
from app.business.conversations import ConversationMessages, Message, UnitOfWork
from app.business.message_withdrawal import MessageWithdrawals, Recalled, withdraw_message
from app.business.shared_facts import Access, Agents, Rooms


class DeleteRefused(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class DeleteBotMessagePort(Protocol):
    # [DRIVING-PORT]: DeleteBotMessagePort.delete_bot_message(viewer, message_id)
    def delete_bot_message(self, viewer: Principal, message_id: str) -> Recalled:
        """Use case: R3.4.
        Concept: a message of the person's own bot, withdrawn.
        Contract: in one unit of work, locks the message, empties it of everything the bot wrote, whatever its
        kind, marks it recalled, empties the excerpts of the replies that cite it, ends the approval request
        whose card it is when nobody has decided it, does the same to the cards that hold its work for
        approval, appends a recall notice for each to the history and commits; the notices are published after
        the commit. A message already recalled returns with nothing changed. It refuses a viewer who is not
        the signed-in owner of the bot that posted it (403), a room the viewer may not see (403), and a
        message in a direct chat or the hidden copy that hands work to an agent (409).
        Not guaranteed: the publication after the commit; that work started from the message stops; that a
        copy elsewhere goes, such as a notification or a vote on the request.
        """


class DeleteBotMessage:
    def __init__(self, work: UnitOfWork, messages: ConversationMessages, rooms: Rooms, agents: Agents, access: Access,
                 withdrawals: MessageWithdrawals, approvals: ApprovalWithdrawalStaging, clock: Callable[[], int]):
        self.work = work
        self.messages = messages
        self.rooms = rooms
        self.agents = agents
        self.access = access
        self.withdrawals = withdrawals
        self.approvals = approvals
        self.clock = clock

    def delete_bot_message(self, viewer: Principal, message_id: str) -> Recalled:
        self.work.open()
        try:
            message = self.find_own_bot_message(viewer, message_id)
            if (message.metadata or {}).get("recalled"):
                return Recalled(message.id)
            held = self.lock_held_cards(message)
            recalled = self.withdraw(viewer, message)
            for card in held:
                self.withdraw(viewer, card)
            self.work.commit()
            return recalled
        except Exception:
            self.work.rollback()
            raise

    def find_own_bot_message(self, viewer: Principal, message_id: str) -> Message:
        """The message, locked, once every check has passed."""
        if viewer.kind != "human" or not viewer.email:
            raise DeleteRefused(403, "Sign in as the bot's owner")
        message = self.messages.get(message_id, lock=True)
        if message is None or message.type != "workspace.message.posted" or not self.owns_author(viewer, message):
            raise DeleteRefused(403, "Only the bot's owner can delete this message")
        if not message.target.startswith("channel/"):
            raise DeleteRefused(409, "Messages in a direct chat cannot be deleted")
        room = self.rooms.room(message.target.removeprefix("channel/"))
        if room is None or not self.access.can_view_room(viewer, room):
            raise DeleteRefused(403, "No access to this thread")
        if (message.metadata or {}).get("routing_assignment"):
            raise DeleteRefused(409, "This message hands work to another agent and cannot be deleted")
        return message

    def lock_held_cards(self, message: Message) -> tuple[Message, ...]:
        """The cards that ask to start this message's work and wait for an answer. Each is locked before its
        request, as when the card itself is deleted, so the two cannot wait for each other."""
        found = self.approvals.find_held_cards(
            message.network_id, message.target.removeprefix("channel/"), message.id)
        cards = (self.messages.get(card_id, lock=True) for _, card_id in sorted(found, key=lambda pair: pair[1]))
        return tuple(card for card in cards if card is not None and not (card.metadata or {}).get("recalled"))

    def withdraw(self, viewer: Principal, message: Message) -> Recalled:
        """Stages the emptied message, and the end of the request when it is a card."""
        recalled = self.withdrawals.save_withdrawal(withdraw_message(
            message, self.messages.citing(message.id), f"human:{viewer.email}", self.clock()))
        if approval_id := read_approval_id(message):
            self.approvals.end_request(message.network_id, approval_id, message.id)
        return recalled

    def owns_author(self, viewer: Principal, message: Message) -> bool:
        if not message.source.startswith("openagents:"):
            return False
        bot = self.agents.agent(message.source.removeprefix("openagents:"))
        return bot is not None and normalized_email(bot.owner_email) == viewer.email


def read_approval_id(message: Message) -> str | None:
    """The approval request a card shows; None for any other message."""
    if (message.payload or {}).get("message_type") != "approval":
        return None
    approval_id = (message.metadata or {}).get("approval_id")
    return approval_id if isinstance(approval_id, str) else None
