from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo


class CountdownState(StrEnum):
    UNKNOWN = "UNKNOWN"
    RUNNING = "RUNNING"
    ENDED = "ENDED"


@dataclass(frozen=True)
class Countdown:
    state: CountdownState
    exact: bool
    remaining: timedelta | None
    end_utc: datetime | None
    end_local: datetime | None
    timezone: str
    label: str


def format_remaining(remaining: timedelta) -> str:
    total_minutes = int(remaining.total_seconds() // 60)
    days, rest = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return "less than a minute"


def format_local(moment: datetime, tz_name: str) -> str:
    """'Thu 26 Nov 2026, 23:00 WIB' for a UTC moment shown in the user's timezone."""
    return moment.astimezone(ZoneInfo(tz_name)).strftime("%a %d %b %Y, %H:%M %Z")


def compute_countdown(
    end_date: datetime | None,
    now: datetime,
    tz_name: str = "Asia/Jakarta",
    exact: bool = True,
) -> Countdown:
    """Time left until end_date, using the source's real end date.

    No end date means the end is unknown; we never invent one. If the end date is only
    approximate (exact=False) the label says so, because it can be hours off.
    """
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if end_date is None:
        return Countdown(
            CountdownState.UNKNOWN, exact, None, None, None, tz_name, "End date unknown"
        )
    if end_date.utcoffset() is None:
        raise ValueError("end_date must be timezone-aware")
    end_local = end_date.astimezone(ZoneInfo(tz_name))
    remaining = end_date - now
    if remaining <= timedelta(0):
        return Countdown(
            CountdownState.ENDED, exact, timedelta(0), end_date, end_local, tz_name, "Ended"
        )
    label = f"{format_remaining(remaining)} left"
    if not exact:
        label += " (approximate)"
    return Countdown(CountdownState.RUNNING, exact, remaining, end_date, end_local, tz_name, label)
