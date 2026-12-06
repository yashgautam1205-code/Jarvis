"""Validated recurrence calculations for one-time and repeating reminders."""

import calendar
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


RECURRENCE_TYPES = {"daily", "weekly", "monthly", "interval"}
MAX_INTERVAL_MINUTES = 525600
MAX_RECURRENCE_STEPS = 10000


def get_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("A valid IANA time zone is required") from exc


def normalize_local_datetime(value: datetime, tz: ZoneInfo) -> datetime:
    """Convert aware input to UTC or attach a valid local zone to naive input."""
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    candidate = value.replace(tzinfo=tz, fold=0)
    if candidate.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) != value:
        raise ValueError("The local reminder time does not exist in this time zone")
    return candidate.astimezone(timezone.utc)


def _local_occurrence(day, local_time: time, tz: ZoneInfo) -> datetime:
    candidate = datetime.combine(day, local_time).replace(tzinfo=tz, fold=0)
    # A recurrence landing in a DST gap moves forward to the first valid minute.
    for _ in range(181):
        round_trip = candidate.astimezone(timezone.utc).astimezone(tz)
        if round_trip.replace(tzinfo=None) == candidate.replace(tzinfo=None):
            return round_trip.astimezone(timezone.utc)
        candidate = (candidate.replace(tzinfo=None) + timedelta(minutes=1)).replace(tzinfo=tz, fold=0)
    raise ValueError("Could not resolve a local time across a daylight-saving transition")


def next_occurrence(
    current: datetime,
    *,
    recurrence: str,
    timezone_name: str,
    weekdays: list[int] | None = None,
    anchor_day: int | None = None,
    anchor_time: time | None = None,
    interval_minutes: int | None = None,
    after: datetime | None = None,
) -> datetime:
    """Return the next recurrence strictly after current and, when provided, after."""
    tz = get_timezone(timezone_name)
    current_utc = current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)
    after_utc = (
        current_utc
        if after is None
        else after.replace(tzinfo=timezone.utc) if after.tzinfo is None else after.astimezone(timezone.utc)
    )
    if recurrence not in RECURRENCE_TYPES:
        raise ValueError("Unsupported recurrence type")
    if recurrence == "interval":
        if interval_minutes is None or not 1 <= interval_minutes <= MAX_INTERVAL_MINUTES:
            raise ValueError("Custom recurrence interval is out of range")
        step = timedelta(minutes=interval_minutes)
        candidate = current_utc + step
        if candidate <= after_utc:
            skipped = int((after_utc - candidate) // step) + 1
            candidate += step * skipped
        return candidate

    local_current = current_utc.astimezone(tz)
    local_time = anchor_time or local_current.timetz().replace(tzinfo=None)
    if recurrence == "daily":
        day = local_current.date() + timedelta(days=1)
        for _ in range(MAX_RECURRENCE_STEPS):
            candidate = _local_occurrence(day, local_time, tz)
            if candidate > after_utc:
                return candidate
            day += timedelta(days=1)
    elif recurrence == "weekly":
        selected = sorted(set(weekdays or []))
        if not selected or any(day < 0 or day > 6 for day in selected):
            raise ValueError("Weekly recurrence requires weekdays from 0 (Monday) to 6 (Sunday)")
        day = local_current.date() + timedelta(days=1)
        for _ in range(MAX_RECURRENCE_STEPS):
            if day.weekday() in selected:
                candidate = _local_occurrence(day, local_time, tz)
                if candidate > after_utc:
                    return candidate
            day += timedelta(days=1)
    else:
        year, month = local_current.year, local_current.month
        day_of_month = anchor_day or local_current.day
        for _ in range(MAX_RECURRENCE_STEPS):
            month += 1
            if month == 13:
                year += 1
                month = 1
            day = min(day_of_month, calendar.monthrange(year, month)[1])
            candidate = _local_occurrence(datetime(year, month, day).date(), local_time, tz)
            if candidate > after_utc:
                return candidate
    raise ValueError("No recurrence could be calculated within the safety bound")


def quiet_hours_end(
    now: datetime,
    timezone_name: str,
    start: str | None,
    end: str | None,
) -> datetime | None:
    """Return the end of active quiet hours, or None when quiet hours are inactive."""
    if not start or not end or start == end:
        return None
    tz = get_timezone(timezone_name)
    local_now = now.astimezone(tz)
    start_time = time.fromisoformat(start)
    end_time = time.fromisoformat(end)
    local_clock = local_now.timetz().replace(tzinfo=None)
    active = (
        start_time <= local_clock < end_time
        if start_time < end_time
        else local_clock >= start_time or local_clock < end_time
    )
    if not active:
        return None
    end_day = local_now.date()
    if start_time > end_time and local_clock >= start_time:
        end_day += timedelta(days=1)
    return _local_occurrence(end_day, end_time, tz)
