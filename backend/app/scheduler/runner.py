import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from app.core.time import utcnow
from app.scheduler.status import JobOutcome, JobState, JobStatus, RunStatus

logger = logging.getLogger(__name__)

JobFunc = Callable[[], JobOutcome]


@dataclass
class RunResult:
    status: RunStatus
    outcome: JobOutcome | None = None
    error: str | None = None
    duration_seconds: float = 0.0


def _format_counts(counts: dict[str, int]) -> str:
    return " ".join(f"{key}={value}" for key, value in counts.items()) or "-"


class JobRunner:
    """Runs named jobs one at a time each, with logging, bounded retries and status tracking.

    It never raises: whatever a job does, the scheduler thread survives and the failure is
    recorded. A job that is already running is skipped, not queued."""

    def __init__(
        self,
        max_attempts: int = 2,
        backoff_seconds: float = 5.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._max_attempts = max_attempts
        self._backoff = backoff_seconds
        self._sleep = sleep
        self._clock = clock
        self._funcs: dict[str, JobFunc] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._status: dict[str, JobStatus] = {}
        self._state_lock = threading.RLock()

    def register(
        self,
        name: str,
        description: str,
        interval_minutes: int | None,
        func: JobFunc | None,
        disabled_reason: str | None = None,
    ) -> None:
        enabled = func is not None
        with self._state_lock:
            self._status[name] = JobStatus(
                name=name,
                description=description,
                interval_minutes=interval_minutes,
                enabled=enabled,
                disabled_reason=None if enabled else (disabled_reason or "disabled"),
            )
            if func is not None:
                self._funcs[name] = func
                self._locks[name] = threading.Lock()

    def is_enabled(self, name: str) -> bool:
        return name in self._funcs

    def statuses(self) -> list[JobStatus]:
        with self._state_lock:
            return [replace(s, last_counts=dict(s.last_counts)) for s in self._status.values()]

    def status(self, name: str) -> JobStatus:
        with self._state_lock:
            current = self._status[name]
            return replace(current, last_counts=dict(current.last_counts))

    def run(self, name: str) -> RunResult:
        func = self._funcs.get(name)
        if func is None:
            reason = self._status[name].disabled_reason if name in self._status else "unknown job"
            logger.info("Job %s not run: %s", name, reason)
            return RunResult(RunStatus.SKIPPED, error=reason)

        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            with self._state_lock:
                self._status[name].skipped_overlaps += 1
            logger.warning("Job %s skipped: the previous run is still in progress", name)
            return RunResult(RunStatus.SKIPPED, error="previous run still in progress")
        try:
            return self._run_locked(name, func)
        finally:
            lock.release()

    def _run_locked(self, name: str, func: JobFunc) -> RunResult:
        started = self._clock()
        with self._state_lock:
            state = self._status[name]
            state.state = JobState.RUNNING
            state.last_started_at = started
        logger.info("Job %s started at %s", name, started.isoformat())

        outcome: JobOutcome | None = None
        error: str | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                outcome = func()
                error = None
                break
            except Exception as exc:  # the scheduler thread must survive any job failure
                error = f"{type(exc).__name__}: {exc}"
                logger.exception("Job %s attempt %d/%d failed", name, attempt, self._max_attempts)
                if attempt < self._max_attempts:
                    self._sleep(self._backoff * 2 ** (attempt - 1))

        finished = self._clock()
        duration = (finished - started).total_seconds()
        status = outcome.status if outcome is not None else RunStatus.FAILED
        failed = status == RunStatus.FAILED
        with self._state_lock:
            state = self._status[name]
            state.state = JobState.IDLE
            state.last_finished_at = finished
            state.last_duration_seconds = duration
            state.last_status = status
            state.last_counts = dict(outcome.counts) if outcome else {}
            state.last_message = outcome.message if outcome else None
            state.last_error = error
            state.runs += 1
            if failed:
                state.failures += 1
                state.consecutive_failures += 1
            else:
                state.consecutive_failures = 0

        counts = _format_counts(outcome.counts) if outcome else "-"
        log = logger.error if failed else logger.info
        log(
            "Job %s finished at %s: status=%s duration=%.2fs counts: %s%s",
            name,
            finished.isoformat(),
            status.value,
            duration,
            counts,
            f" error: {error}" if error else "",
        )
        return RunResult(status, outcome, error, duration)
