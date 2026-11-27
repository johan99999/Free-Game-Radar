from datetime import UTC, datetime, timedelta

import pytest

from app.services.countdown import (
    CountdownState,
    compute_countdown,
    format_local,
    format_remaining,
)

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def test_unknown_end_is_displayed_as_unknown() -> None:
    result = compute_countdown(None, NOW)
    assert result.state == CountdownState.UNKNOWN
    assert result.label == "End date unknown"
    assert result.remaining is None
    assert result.end_local is None


def test_running_countdown_uses_the_real_end_date() -> None:
    end = datetime(2026, 11, 26, 16, 0, tzinfo=UTC)
    result = compute_countdown(end, NOW)
    assert result.state == CountdownState.RUNNING
    assert result.remaining == end - NOW
    assert result.label == "6d 4h left"
    assert result.end_utc == end


def test_default_timezone_is_jakarta() -> None:
    end = datetime(2026, 11, 26, 16, 0, tzinfo=UTC)
    result = compute_countdown(end, NOW)
    assert result.timezone == "Asia/Jakarta"
    assert result.end_local is not None
    assert result.end_local.hour == 23  # 16:00 UTC is 23:00 at +07:00
    assert result.end_local.utcoffset() == timedelta(hours=7)


def test_other_timezones_convert() -> None:
    end = datetime(2026, 11, 26, 16, 0, tzinfo=UTC)
    result = compute_countdown(end, NOW, "America/New_York")
    assert result.end_local is not None
    assert result.end_local.hour == 11  # UTC-5 in late November
    assert result.end_utc == end  # the stored instant never changes


def test_format_local_shows_the_users_clock_time() -> None:
    end = datetime(2026, 11, 26, 16, 0, tzinfo=UTC)
    text = format_local(end, "Asia/Jakarta")
    assert "26 Nov 2026" in text
    assert "23:00" in text


def test_ended_countdown() -> None:
    assert compute_countdown(NOW - timedelta(seconds=1), NOW).state == CountdownState.ENDED
    assert compute_countdown(NOW, NOW).label == "Ended"  # exactly at the end counts as ended


def test_approximate_end_dates_say_so() -> None:
    result = compute_countdown(NOW + timedelta(hours=5), NOW, exact=False)
    assert result.exact is False
    assert result.label == "5h 0m left (approximate)"


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(seconds=59), "less than a minute"),
        (timedelta(seconds=61), "1m"),
        (timedelta(minutes=90), "1h 30m"),
        (timedelta(hours=25), "1d 1h"),
        (timedelta(days=3), "3d 0h"),
    ],
)
def test_format_remaining(delta: timedelta, expected: str) -> None:
    assert format_remaining(delta) == expected


def test_naive_datetimes_are_rejected() -> None:
    with pytest.raises(ValueError):
        compute_countdown(datetime(2026, 11, 26, 16, 0), NOW)
    with pytest.raises(ValueError):
        compute_countdown(NOW, datetime(2026, 11, 20, 12, 0))
