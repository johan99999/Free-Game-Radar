import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest

from app.scheduler.runner import JobRunner
from app.scheduler.status import JobOutcome, JobState, RunStatus


class Clock:
    """Each call returns a moment 2 seconds after the previous one (a run calls it twice)."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        value = self.now
        self.now += timedelta(seconds=2)
        return value


def make_runner(max_attempts: int = 2, sleeps: list[float] | None = None) -> JobRunner:
    record = sleeps if sleeps is not None else []
    return JobRunner(
        max_attempts=max_attempts, backoff_seconds=5.0, sleep=record.append, clock=Clock()
    )


def test_successful_run_updates_status() -> None:
    runner = make_runner()
    runner.register("scan", "Scan things", 30, lambda: JobOutcome(RunStatus.SUCCESS, {"new": 2}))
    result = runner.run("scan")
    assert result.status == RunStatus.SUCCESS
    assert result.duration_seconds == 2.0
    status = runner.status("scan")
    assert status.runs == 1
    assert status.failures == 0
    assert status.state == JobState.IDLE
    assert status.last_status == RunStatus.SUCCESS
    assert status.last_counts == {"new": 2}
    assert status.last_duration_seconds == 2.0
    assert status.last_started_at == datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    assert status.last_finished_at == datetime(2026, 11, 22, 12, 0, 2, tzinfo=UTC)


def test_start_finish_duration_and_counts_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    runner = make_runner()
    runner.register("scan", "Scan", 30, lambda: JobOutcome(RunStatus.SUCCESS, {"new": 2}))
    with caplog.at_level(logging.INFO, logger="app.scheduler.runner"):
        runner.run("scan")
    text = caplog.text
    assert "Job scan started at 2026-11-22T12:00:00" in text
    assert "Job scan finished at 2026-11-22T12:00:02" in text
    assert "duration=2.00s" in text
    assert "new=2" in text


def test_failures_are_retried_with_backoff_then_succeed() -> None:
    sleeps: list[float] = []
    runner = make_runner(max_attempts=3, sleeps=sleeps)
    calls: list[int] = []

    def flaky() -> JobOutcome:
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("temporary")
        return JobOutcome()

    runner.register("scan", "Scan", 30, flaky)
    result = runner.run("scan")
    assert result.status == RunStatus.SUCCESS
    assert len(calls) == 3
    assert sleeps == [5.0, 10.0]  # exponential backoff, bounded by max_attempts
    assert runner.status("scan").failures == 0


def test_a_job_that_keeps_failing_is_recorded_not_raised() -> None:
    sleeps: list[float] = []
    runner = make_runner(max_attempts=2, sleeps=sleeps)

    def boom() -> JobOutcome:
        raise RuntimeError("boom")

    runner.register("scan", "Scan", 30, boom)
    result = runner.run("scan")
    assert result.status == RunStatus.FAILED
    assert result.error == "RuntimeError: boom"
    assert sleeps == [5.0]
    status = runner.status("scan")
    assert (status.failures, status.consecutive_failures) == (1, 1)
    assert status.last_error == "RuntimeError: boom"
    runner.run("scan")
    assert runner.status("scan").consecutive_failures == 2


def test_consecutive_failures_reset_after_a_success() -> None:
    runner = make_runner(max_attempts=1)
    outcomes = [JobOutcome(RunStatus.FAILED), JobOutcome(RunStatus.PARTIAL)]
    runner.register("scan", "Scan", 30, lambda: outcomes.pop(0))
    runner.run("scan")
    assert runner.status("scan").consecutive_failures == 1
    runner.run("scan")
    assert runner.status("scan").consecutive_failures == 0  # PARTIAL is not a failure
    assert runner.status("scan").failures == 1


def test_a_failed_outcome_is_not_retried() -> None:
    sleeps: list[float] = []
    runner = make_runner(max_attempts=3, sleeps=sleeps)
    calls: list[int] = []

    def failing() -> JobOutcome:
        calls.append(1)
        return JobOutcome(RunStatus.FAILED, message="all sources down")

    runner.register("scan", "Scan", 30, failing)
    runner.run("scan")
    assert len(calls) == 1
    assert sleeps == []
    assert runner.status("scan").last_message == "all sources down"


def test_overlapping_runs_are_skipped() -> None:
    runner = make_runner()
    entered = threading.Event()
    release = threading.Event()

    def slow() -> JobOutcome:
        entered.set()
        assert release.wait(5)
        return JobOutcome()

    runner.register("scan", "Scan", 30, slow)
    first_result: list[RunStatus] = []
    worker = threading.Thread(target=lambda: first_result.append(runner.run("scan").status))
    worker.start()
    try:
        assert entered.wait(5)
        assert runner.status("scan").state == JobState.RUNNING
        second = runner.run("scan")  # the first run is still in progress
        assert second.status == RunStatus.SKIPPED
        assert runner.status("scan").skipped_overlaps == 1
    finally:
        release.set()
        worker.join(5)
    assert first_result == [RunStatus.SUCCESS]
    assert runner.status("scan").runs == 1  # the skipped attempt is not counted as a run
    assert runner.run("scan").status == RunStatus.SUCCESS  # free again afterwards


def test_jobs_are_independent_of_each_other() -> None:
    runner = make_runner(max_attempts=1)

    def boom() -> JobOutcome:
        raise RuntimeError("boom")

    runner.register("bad", "Bad", 5, boom)
    runner.register("good", "Good", 5, lambda: JobOutcome(RunStatus.SUCCESS, {"n": 1}))
    assert runner.run("bad").status == RunStatus.FAILED
    assert runner.run("good").status == RunStatus.SUCCESS


def test_disabled_and_unknown_jobs_do_not_run() -> None:
    runner = make_runner()
    runner.register("later", "Phase 6 job", 5, None, "arrives in Phase 6")
    result = runner.run("later")
    assert result.status == RunStatus.SKIPPED
    assert result.error == "arrives in Phase 6"
    status = runner.status("later")
    assert status.enabled is False
    assert status.disabled_reason == "arrives in Phase 6"
    assert runner.is_enabled("later") is False
    assert runner.run("nope").status == RunStatus.SKIPPED


def test_statuses_are_copies() -> None:
    runner = make_runner()
    runner.register("scan", "Scan", 30, lambda: JobOutcome(RunStatus.SUCCESS, {"new": 1}))
    runner.run("scan")
    snapshot = runner.statuses()[0]
    snapshot.runs = 99
    snapshot.last_counts["new"] = 99
    assert runner.status("scan").runs == 1
    assert runner.status("scan").last_counts == {"new": 1}
