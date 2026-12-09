"""Recognize the addresses assigned to guests and their agents."""

from typing import Optional

from app.business.guest_links import GUEST_DOMAIN, is_guest_source as is_guest_source

GUEST_CAPABILITY = "guest_turns"


def is_guest_email(email: Optional[str]) -> bool:
    return bool(email) and email.strip().lower().endswith("@" + GUEST_DOMAIN)


def is_guest_agent(member) -> bool:
    return member is not None and is_guest_email(getattr(member, "owner_email", None))


def guest_agent_id(email: str | None) -> str | None:
    local = (email or "").strip().lower().split("@", 1)[0]
    return local[len("guest-"):] if is_guest_email(email) and local.startswith("guest-") else None
