from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.scheduler.policy import first_run_time

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
INTERVAL = timedelta(minutes=30)
DELAY = timedelta(seconds=10)


def test_first_run_is_soon_when_there_is_no_history() -> None:
    assert first_run_time(NOW, INTERVAL, None, DELAY) == NOW + DELAY


def test_first_run_waits_for_the_interval_after_the_last_success() -> None:
    last = NOW - timedelta(minutes=10)
    assert first_run_time(NOW, INTERVAL, last, DELAY) == NOW + timedelta(minutes=20)


def test_overdue_jobs_run_after_the_startup_delay_not_instantly() -> None:
    last = NOW - timedelta(hours=5)
    assert first_run_time(NOW, INTERVAL, last, DELAY) == NOW + DELAY


def test_default_job_settings() -> None:
    s = Settings(_env_file=None)
    assert s.scheduler_enabled is True
    assert s.giveaway_scan_interval_minutes == 30
    assert s.price_scan_interval_minutes == 360
    assert (s.expire_check_interval_minutes, s.reminder_prepare_interval_minutes) == (5, 5)
    assert (s.job_max_attempts, s.job_retry_backoff_seconds) == (2, 5.0)


def test_intervals_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIVEAWAY_SCAN_INTERVAL_MINUTES", "45")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    s = Settings(_env_file=None)
    assert s.giveaway_scan_interval_minutes == 45
    assert s.scheduler_enabled is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"giveaway_scan_interval_minutes": 1},  # would hammer the sources
        {"price_scan_interval_minutes": 5},
        {"wishlist_sync_interval_minutes": 10},
        {"job_max_attempts": 0},
        {"job_max_attempts": 50},
        {"job_retry_backoff_seconds": -1},
    ],
)
def test_dangerous_scheduler_settings_are_rejected(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)
