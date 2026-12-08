"""A person's quiet hours on a device: pushes arrive silently instead of ringing.

Pixel Team #176. The phone sends its quiet hours with its registration, as
`prefs.quiet` (devices.py keeps `prefs` as the phone sent it):

    {"from": "22:00", "to": "07:00", "days": [0, ..., 6] | null,
     "timezone": "Asia/Bangkok", "except": ["mention", "approval"]}

`days` are the days a quiet window starts on (0 = Monday; null = every day),
so 22:00 Friday to 07:00 Saturday belongs to Friday. A push whose reason is in
`except` rings as usual. A quiet push is still delivered, to the notification
centre, with no sound and no banner (APNs interruption-level "passive"): what
was said is never lost, only not announced. Anything malformed means "not
quiet", so a bad value can never silence a phone for good.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Asia/Bangkok"


def _minutes(value) -> int | None:
    if not isinstance(value, str) or ":" not in value:
        return None
    hour, _, minute = value.partition(":")
    if not (hour.isdigit() and minute.isdigit()):
        return None
    h, m = int(hour), int(minute)
    return h * 60 + m if 0 <= h <= 23 and 0 <= m <= 59 else None


def quiet_now(prefs, reason: str | None, now: datetime | None = None) -> bool:
    """Whether a push for `reason` to a device with these prefs goes out silently now."""
    quiet = prefs.get("quiet") if isinstance(prefs, dict) else None
    if not isinstance(quiet, dict) or quiet.get("on") is False:
        return False
    start, end = _minutes(quiet.get("from")), _minutes(quiet.get("to"))
    if start is None or end is None or start == end:
        return False
    if reason and reason in (quiet.get("except") or []):
        return False
    days = quiet.get("days")
    if days is not None and not (isinstance(days, list) and all(isinstance(d, int) for d in days)):
        return False
    try:
        zone = ZoneInfo(str(quiet.get("timezone") or DEFAULT_TIMEZONE))
    except (ZoneInfoNotFoundError, ValueError):
        return False
    local = (now or datetime.now(timezone.utc)).astimezone(zone)
    minute = local.hour * 60 + local.minute

    def starts_on(day: datetime) -> bool:
        return days is None or day.weekday() in days

    if start < end:
        return start <= minute < end and starts_on(local)
    # Overnight: the evening part belongs to today, the morning part to yesterday.
    if minute >= start:
        return starts_on(local)
    return minute < end and starts_on(local - timedelta(days=1))
