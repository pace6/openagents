"""Decide whether a Workspace person has been seen recently."""

from datetime import datetime, timedelta, timezone


ONLINE_SECONDS = 120


def online(last_seen: datetime | None, now: datetime) -> bool:
    if last_seen is None:
        return False
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    return now - last_seen <= timedelta(seconds=ONLINE_SECONDS)
