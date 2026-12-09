"""Shared author labels for attributed message context."""

from typing import Optional


def speaker_label(source: str, payload: Optional[dict] = None) -> str:
    """Short author label for speaker-attributed context.

    Agents by agent name; humans by their profile name (stamped on the
    payload server-side), else the client-sent name, else the email local
    part. Flattened to one short token run so a name
    can never inject extra transcript lines or fake labels.
    """
    import re as _re

    payload = payload or {}
    source = source or ""
    if source.startswith("openagents:"):
        name = source[len("openagents:") :]
    elif source.startswith("system:"):
        # Timer fires, routine kicks, watch wake-ups: label as the system
        # source so the assistant never mistakes them for a human speaking.
        name = source
    else:
        name = (payload.get("sender_display_name") or "").strip()
        if not name:
            # Older messages carry no server-stamped name; the client's
            # sender_name is usable unless it is just the email again.
            name = (payload.get("sender_name") or "").strip()
            if "@" in name or name.lower() in ("user", "unknown"):
                name = ""
        if not name:
            email = (payload.get("sender_email") or "").strip()
            name = email.split("@", 1)[0] if email else ""
    name = _re.sub(r"[\s\[\]]+", " ", name).strip()
    return name[:40] or "user"
