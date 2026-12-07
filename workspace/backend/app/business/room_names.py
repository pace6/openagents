"""Names reserved for server-generated rooms."""

ASSISTANT_ROOM_PREFIX = "assistant-note-v1-7c3a8f91-"
PERSONAL_ONLY = "Yumi is your personal assistant. Open a direct conversation with Yumi instead."


def is_assistant_room(name: str | None) -> bool:
    return isinstance(name, str) and name.startswith(ASSISTANT_ROOM_PREFIX)


VISIBILITY_ALIASES = {"workspace": "public", "team": "public", "public": "public", "private": "private"}


def normalize_visibility(value: str | None, default: str | None = None) -> str | None:
    """Resolve a wire visibility name to the stored visibility."""
    if value is None:
        return default
    name = str(value).strip().lower()
    return VISIBILITY_ALIASES.get(name) if name else default
