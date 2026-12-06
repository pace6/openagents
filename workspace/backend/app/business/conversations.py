"""Reading conversations and keeping a participant's place in them."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Message:
    id: str
    network_id: str
    type: str
    source: str
    target: str
    timestamp: int
    payload: dict | None
    metadata: dict | None
    visibility: str | None


@dataclass(frozen=True)
class Poll:
    channel: str | None
    target: str | None
    conversation: str | None
    member: str | None
    after: str | None
    before: str | None
    sort: str | None
    limit: int
    event_type: str | None
    search: str | None
    exclude_message_types: str | None
    hidden_targets: set[str]
    dm_addresses: list[str] | None


@dataclass(frozen=True)
class LatestHistory:
    limit: int
    offset: int


@dataclass(frozen=True)
class SnapshotHistory:
    before: int
    limit: int
    offset: int
    exclude_message: str | None


@dataclass(frozen=True)
class GuestHistory:
    limit: int
    after: str | None
    before: str | None


@dataclass(frozen=True)
class AssistantHistory:
    room: str
    before: int
    after: int


@dataclass(frozen=True)
class RoomHistory:
    room: str
    window: LatestHistory | SnapshotHistory | GuestHistory


@dataclass(frozen=True)
class DirectHistory:
    sender: str
    recipient: str
    window: SnapshotHistory


@dataclass(frozen=True)
class Page:
    rows: list[Message]
    after_position: dict | None = None
    head_snapshot: dict | None = None
    empty_membership: bool = False
    invalid_conversation: bool = False
    scanned_cursor: str | None = None
    scanned_more: bool | None = None
    private_note: Message | None = None


class UnknownHistoryCursor(ValueError):
    pass


class UnitOfWork(Protocol):
    def open(self) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def after_commit(self, effect: Callable[[], None]) -> None: ...


class Messages(Protocol):
    def page(self, request: Poll | RoomHistory | DirectHistory | AssistantHistory) -> Page: ...

    def save_read_marker(self, person: str, markers: dict[str, int | None]) -> tuple[dict, dict]: ...


class Inbox(Protocol):
    def after(self, agent: str, request: Poll) -> Page: ...


class ConversationReads:
    def __init__(self, work: UnitOfWork, messages: Messages, inbox: Inbox):
        self.work = work
        self.messages = messages
        self.inbox = inbox

    def _run(self, operation, *args):
        self.work.open()
        try:
            result = operation(*args)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return result

    def read_room(self, request: Poll | RoomHistory | AssistantHistory, *, may_read: bool) -> Page:
        return self._run(self.messages.page, request) if may_read else Page([])

    def read_dm(self, request: Poll | DirectHistory) -> Page:
        return self._run(self.messages.page, request)

    def take_inbox(self, agent: str, request: Poll) -> Page:
        return self._run(self.inbox.after, agent, request)

    def mark_read(self, person: str, markers: dict[str, int | None]) -> tuple[dict, dict]:
        return self._run(self.messages.save_read_marker, person, markers)
