"""Bind the assistant-note driving operations to the request session."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager

from app.business.assistant_notes import AssistantNotePort


_binding: tuple[AssistantNotePort, Callable[..., AbstractContextManager]]


def bind_assistant_notes(operations: AssistantNotePort, open_scope):
    global _binding
    _binding = operations, open_scope


@contextmanager
def assistant_notes(session, workspace_id, **scope) -> Iterator[AssistantNotePort]:
    operations, open_scope = _binding
    with open_scope(session, workspace_id, **scope):
        yield operations
