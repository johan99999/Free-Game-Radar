from datetime import datetime, timedelta


def first_run_time(
    now: datetime,
    interval: timedelta,
    last_success: datetime | None,
    startup_delay: timedelta,
) -> datetime:
    """When a job should first run after the app starts.

    No previous success -> shortly after startup. Otherwise wait until one interval after the
    last success, so restarting the app (or uvicorn --reload) never causes a burst of requests
    to the same source. Never earlier than the startup delay."""
    earliest = now + startup_delay
    if last_success is None:
        return earliest
    return max(earliest, last_success + interval)
