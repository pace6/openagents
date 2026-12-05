"""Names reserved for server-generated rooms."""

ASSISTANT_ROOM_PREFIX = "assistant-note-v1-7c3a8f91-"


def is_assistant_room(name: str | None) -> bool:
    return isinstance(name, str) and name.startswith(ASSISTANT_ROOM_PREFIX)
