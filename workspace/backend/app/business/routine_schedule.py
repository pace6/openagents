"""Schedule validation and UTC calendar rules shared by routine editors and the scheduler."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import ClassVar


@dataclass(frozen=True)
class RoutineScheduleInput:
    hour: int | None = None
    minute: int | None = None
    days: list[int] | None = None
    interval_minutes: int | None = None


@dataclass(frozen=True)
class DailySchedule:
    hour: int
    minute: int
    days: list[int] | None = None
    interval_minutes: ClassVar[None] = None


@dataclass(frozen=True)
class IntervalSchedule:
    interval_minutes: int
    hour: ClassVar[None] = None
    minute: ClassVar[None] = None
    days: ClassVar[None] = None


RoutineSchedule = DailySchedule | IntervalSchedule


@dataclass(frozen=True)
class StoredSchedule:
    hour: int | None
    minute: int | None
    days: list[int] | None
    interval_minutes: int | None


def effective_schedule(schedule: RoutineSchedule | StoredSchedule) -> RoutineSchedule:
    if not isinstance(schedule, StoredSchedule):
        return schedule
    if schedule.interval_minutes is not None:
        return IntervalSchedule(schedule.interval_minutes)
    if schedule.hour is None or schedule.minute is None:
        raise TypeError("A daily schedule requires an hour and minute")
    return DailySchedule(schedule.hour, schedule.minute, schedule.days)


class ScheduleRejected(ValueError):
    pass


def _validate_daily(schedule: RoutineScheduleInput) -> None:
    if schedule.hour is None or schedule.minute is None:
        raise ScheduleRejected("hour and minute are both required in daily mode")
    if not 0 <= schedule.hour <= 23:
        raise ScheduleRejected("hour must be 0-23")
    if not 0 <= schedule.minute <= 59:
        raise ScheduleRejected("minute must be 0-59")
    if schedule.days is not None and (not schedule.days or not all(0 <= d <= 6 for d in schedule.days)):
        raise ScheduleRejected("days must be array of 0-6 (Mon=0, Sun=6)")


def _validate_interval(interval: int) -> None:
    if not 1 <= interval <= 1440:
        raise ScheduleRejected("interval_minutes must be 1-1440")


def validate_schedule(schedule: RoutineScheduleInput) -> RoutineSchedule:
    daily = schedule.hour is not None or schedule.minute is not None
    interval = schedule.interval_minutes is not None
    if interval and daily:
        raise ScheduleRejected("Specify either interval_minutes OR hour/minute, not both")
    if not interval and not daily:
        raise ScheduleRejected("Specify either interval_minutes OR hour/minute")
    if schedule.interval_minutes is not None:
        _validate_interval(schedule.interval_minutes)
        if schedule.days is not None:
            raise ScheduleRejected("days is not allowed in interval mode")
        return IntervalSchedule(schedule.interval_minutes)
    _validate_daily(schedule)
    return DailySchedule(schedule.hour, schedule.minute, schedule.days)


def revise_schedule(current: RoutineSchedule | StoredSchedule,
                    requested: RoutineScheduleInput) -> RoutineSchedule | StoredSchedule:
    interval = requested.interval_minutes
    daily = any(value is not None for value in (requested.hour, requested.minute, requested.days))
    if interval is not None:
        if daily:
            raise ScheduleRejected("Specify either interval_minutes OR hour/minute, not both")
        _validate_interval(interval)
        return current if interval == current.interval_minutes else IntervalSchedule(interval)
    if not daily:
        return current
    schedule = replace(
        requested,
        hour=requested.hour if requested.hour is not None else current.hour,
        minute=requested.minute if requested.minute is not None else current.minute,
        days=current.days if requested.days is None and current.interval_minutes is None else requested.days,
    )
    _validate_daily(replace(schedule, days=requested.days))
    if (current.interval_minutes is None and current.hour == schedule.hour and current.minute == schedule.minute
            and _weekdays(current.days) == _weekdays(schedule.days)):
        return current
    return DailySchedule(schedule.hour, schedule.minute, schedule.days)


def _weekdays(days: list[int] | None) -> set[int]:
    return set(range(7) if days is None else days)


def compute_next_fires_at(hour: int | None, minute: int | None, days: list[int] | None,
                          interval_minutes: int | None = None, *, now: datetime | None = None) -> datetime:
    now = now if now is not None else datetime.now(timezone.utc)
    if interval_minutes is not None:
        return now + timedelta(minutes=interval_minutes)
    today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if days is None:
        return today if today > now else today + timedelta(days=1)
    for offset in range(8):
        candidate = today + timedelta(days=offset)
        if (now.weekday() + offset) % 7 in days and candidate > now:
            return candidate
    return today + timedelta(days=1)


def describe_schedule(schedule: RoutineSchedule | StoredSchedule) -> str:
    schedule = effective_schedule(schedule)
    interval = schedule.interval_minutes
    if interval is not None:
        if interval >= 60:
            hours, minutes = divmod(interval, 60)
            return f"Every {hours}h{f' {minutes}m' if minutes else ''}"
        return f"Every {interval} minutes"
    time = f"{schedule.hour:02d}:{schedule.minute:02d} UTC"
    if schedule.days is None:
        return f"Every day at {time}"
    names = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    return f"{', '.join(names[day] for day in sorted(schedule.days) if 0 <= day <= 6)} at {time}"
