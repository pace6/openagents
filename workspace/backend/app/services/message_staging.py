"""Give existing parent workflows the message entry bound at startup."""

import asyncio
from collections.abc import Callable
from typing import Protocol

from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected

from app.business.room_messages import PreparedDestination
from app.business.conversations import ApprovedTarget, Message


class StageMessage(Protocol):
    async def __call__(self, event: Event, workspace, db, *, token: str | None = None,
                       bearer: str | None = None, pinned: PreparedDestination | None = None,
                       item: str | None = None, notices: list | None = None,
                       stage_parent: Callable[[], None] | None = None) -> Event: ...


stage_message: StageMessage
_append_history: Callable[[object, Message], None]
_append_assistant_note: Callable[[object, Message], None]


def bind_message_writes(entry: StageMessage, history: Callable[[object, Message], None],
                        assistant_note: Callable[[object, Message], None]) -> None:
    global stage_message, _append_history, _append_assistant_note
    stage_message = entry
    _append_history = history
    _append_assistant_note = assistant_note


def append_history(db, message: Message) -> None:
    _append_history(db, message)


def append_assistant_note(db, message: Message) -> None:
    _append_assistant_note(db, message)


async def try_stage_message(event: Event, workspace, db, *, token=None, notices=None, stage_parent=None) -> Event | None:
    """Translate rejection for parent operations that handle it as a missing post."""
    try:
        return await stage_message(event, workspace, db, token=token, notices=notices, stage_parent=stage_parent)
    except EventRejected:
        return None


def try_stage_message_blocking(event: Event, workspace, db, *, token=None, notices=None, stage_parent=None) -> Event | None:
    return asyncio.run(try_stage_message(event, workspace, db, token=token, notices=notices, stage_parent=stage_parent))


def stage_legacy_approval_message(db, workspace, event: Event, *, approved_agent=None):
    """Stage a consent or artifact message at its existing transaction boundary."""
    if approved_agent:
        asyncio.run(stage_message(event, workspace, db, token=workspace.password_hash, pinned=ApprovedTarget(approved_agent)))
    elif try_stage_message_blocking(event, workspace, db, token=workspace.password_hash) is not None:
        db.commit()
