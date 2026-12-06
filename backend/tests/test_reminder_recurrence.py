from datetime import datetime, time, timezone

import pytest

from app.services.reminder_recurrence import (
    get_timezone,
    next_occurrence,
    normalize_local_datetime,
    quiet_hours_end,
)


def test_daily_recurrence_preserves_wall_clock_across_spring_dst():
    current = datetime(2025, 3, 8, 14, 0, tzinfo=timezone.utc)
    next_at = next_occurrence(
        current,
        recurrence="daily",
        timezone_name="America/New_York",
    )
    assert next_at == datetime(2025, 3, 9, 13, 0, tzinfo=timezone.utc)


def test_daily_recurrence_moves_nonexistent_dst_time_forward():
    tz = get_timezone("America/New_York")
    current = normalize_local_datetime(datetime(2025, 3, 8, 2, 30), tz)
    next_at = next_occurrence(
        current,
        recurrence="daily",
        timezone_name="America/New_York",
    )
    assert next_at.astimezone(tz).replace(tzinfo=None) == datetime(2025, 3, 9, 3, 0)
    following = next_occurrence(
        next_at,
        recurrence="daily",
        timezone_name="America/New_York",
        anchor_time=time(2, 30),
    )
    assert following.astimezone(tz).replace(tzinfo=None) == datetime(2025, 3, 10, 2, 30)


def test_weekly_recurrence_uses_selected_weekdays_after_timezone_boundary():
    current = datetime(2025, 3, 7, 14, 0, tzinfo=timezone.utc)
    next_at = next_occurrence(
        current,
        recurrence="weekly",
        timezone_name="America/New_York",
        weekdays=[0, 2, 4],
    )
    assert next_at == datetime(2025, 3, 10, 13, 0, tzinfo=timezone.utc)


def test_monthly_recurrence_clamps_to_last_day_of_shorter_month():
    current = datetime(2025, 1, 31, 15, 0, tzinfo=timezone.utc)
    next_at = next_occurrence(
        current,
        recurrence="monthly",
        timezone_name="UTC",
    )
    assert next_at == datetime(2025, 2, 28, 15, 0, tzinfo=timezone.utc)
    following = next_occurrence(
        next_at,
        recurrence="monthly",
        timezone_name="UTC",
        anchor_day=31,
    )
    assert following == datetime(2025, 3, 31, 15, 0, tzinfo=timezone.utc)


def test_custom_interval_skips_missed_intervals_without_bursting():
    current = datetime(2025, 1, 1, 0, 0, tzinfo=timezone.utc)
    now = datetime(2025, 1, 1, 1, 5, tzinfo=timezone.utc)
    next_at = next_occurrence(
        current,
        recurrence="interval",
        timezone_name="UTC",
        interval_minutes=30,
        after=now,
    )
    assert next_at == datetime(2025, 1, 1, 1, 30, tzinfo=timezone.utc)


def test_invalid_timezone_and_interval_are_rejected():
    with pytest.raises(ValueError, match="IANA time zone"):
        get_timezone("Not/A_Timezone")
    with pytest.raises(ValueError, match="out of range"):
        next_occurrence(
            datetime(2025, 1, 1, tzinfo=timezone.utc),
            recurrence="interval",
            timezone_name="UTC",
            interval_minutes=0,
        )


def test_overnight_quiet_hours_resolve_across_spring_dst():
    now = datetime(2025, 3, 9, 6, 30, tzinfo=timezone.utc)
    quiet_end = quiet_hours_end(
        now,
        "America/New_York",
        "22:00",
        "03:30",
    )
    assert quiet_end == datetime(2025, 3, 9, 7, 30, tzinfo=timezone.utc)


def test_quiet_hours_return_none_when_inactive():
    now = datetime(2025, 3, 9, 15, 0, tzinfo=timezone.utc)
    assert quiet_hours_end(now, "America/New_York", "22:00", "07:00") is None
