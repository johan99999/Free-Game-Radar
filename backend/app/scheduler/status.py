from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class RunStatus(StrEnum):
    SUCCESS = "SUCCESS"
    PARTIAL = "PARTIAL"  # finished, but something inside failed (e.g. one source)
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"  # did not run (already running, or nothing to do)


class JobState(StrEnum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"


@dataclass
class JobOutcome:
    status: RunStatus = RunStatus.SUCCESS
    counts: dict[str, int] = field(default_factory=dict)
    message: str | None = None


@dataclass
class JobStatus:
    name: str
    description: str
    interval_minutes: int | None
    enabled: bool
    disabled_reason: str | None = None
    state: JobState = JobState.IDLE
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    last_duration_seconds: float | None = None
    last_status: RunStatus | None = None
    last_counts: dict[str, int] = field(default_factory=dict)
    last_message: str | None = None
    last_error: str | None = None
    runs: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    skipped_overlaps: int = 0
