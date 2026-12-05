import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import __version__
from app.db.session import get_session
from app.repositories.promotions import PromotionRepository
from app.repositories.reminders import ReminderRepository
from app.repositories.scan_logs import ScanLogRepository

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["status"])


class JobView(BaseModel):
    name: str
    description: str
    interval_minutes: int | None
    enabled: bool
    disabled_reason: str | None
    state: str
    next_run_time: datetime | None
    last_started_at: datetime | None
    last_finished_at: datetime | None
    last_duration_seconds: float | None
    last_status: str | None
    last_counts: dict[str, int]
    last_message: str | None
    last_error: str | None
    runs: int
    failures: int
    consecutive_failures: int
    skipped_overlaps: int


class SchedulerView(BaseModel):
    enabled: bool
    running: bool
    started_at: datetime | None
    jobs: list[JobView]


class SourceView(BaseModel):
    source: str
    last_scan_at: datetime | None
    last_scan_status: str | None
    last_scan_error: str | None
    last_success_at: datetime | None


class StatusResponse(BaseModel):
    status: str
    app: str
    version: str
    environment: str
    database: str
    scheduler: SchedulerView
    sources: list[SourceView]
    open_promotions: int
    pending_reminders: int
    due_reminders: int
    time_utc: datetime


def _scheduler_view(request: Request) -> SchedulerView:
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        return SchedulerView(enabled=False, running=False, started_at=None, jobs=[])
    state = scheduler.status()
    jobs = []
    for view in state.jobs:
        s = view.status
        jobs.append(
            JobView(
                name=s.name,
                description=s.description,
                interval_minutes=s.interval_minutes,
                enabled=s.enabled,
                disabled_reason=s.disabled_reason,
                state=s.state.value,
                next_run_time=view.next_run_time,
                last_started_at=s.last_started_at,
                last_finished_at=s.last_finished_at,
                last_duration_seconds=s.last_duration_seconds,
                last_status=s.last_status.value if s.last_status else None,
                last_counts=s.last_counts,
                last_message=s.last_message,
                last_error=s.last_error,
                runs=s.runs,
                failures=s.failures,
                consecutive_failures=s.consecutive_failures,
                skipped_overlaps=s.skipped_overlaps,
            )
        )
    return SchedulerView(
        enabled=True, running=state.running, started_at=state.started_at, jobs=jobs
    )


@router.get("/status", response_model=StatusResponse)
def status(
    request: Request,
    response: Response,
    session: Annotated[Session, Depends(get_session)],
) -> StatusResponse:
    """Scheduler and data status. Job counters are in memory (they reset on restart); the scan
    times and promotion/reminder counts come from the database and survive restarts."""
    now = datetime.now(UTC)
    scheduler = _scheduler_view(request)
    sources: list[SourceView] = []
    open_promotions = pending = due = 0
    database = "ok"
    try:
        logs = ScanLogRepository(session)
        names = set(logs.sources())
        scheduler_service = getattr(request.app.state, "scheduler", None)
        if scheduler_service is not None:
            names |= {adapter.source for adapter in scheduler_service.ctx.adapters}
        for name in sorted(names):
            latest = logs.latest(name)
            success = logs.latest_success(name)
            sources.append(
                SourceView(
                    source=name,
                    last_scan_at=latest.started_at if latest else None,
                    last_scan_status=latest.status.value if latest else None,
                    last_scan_error=latest.error if latest else None,
                    last_success_at=success.started_at if success else None,
                )
            )
        open_promotions = len(PromotionRepository(session).list_open())
        reminders = ReminderRepository(session)
        pending = reminders.count_pending()
        due = reminders.count_due(now)
    except SQLAlchemyError:
        logger.exception("Status: database query failed (are migrations applied?)")
        database = "error"
        response.status_code = 503
    return StatusResponse(
        status="ok" if database == "ok" else "degraded",
        app="free-game-radar",
        version=__version__,
        environment=request.app.state.settings.app_env,
        database=database,
        scheduler=scheduler,
        sources=sources,
        open_promotions=open_promotions,
        pending_reminders=pending,
        due_reminders=due,
        time_utc=now,
    )
