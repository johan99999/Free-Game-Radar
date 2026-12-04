import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.db.session import session_scope
from app.repositories.price_history import PriceHistoryRepository
from app.repositories.scan_logs import ScanLogRepository
from app.scheduler import jobs
from app.scheduler.jobs import JobContext
from app.scheduler.policy import first_run_time
from app.scheduler.runner import JobRunner, RunResult
from app.scheduler.status import JobStatus

logger = logging.getLogger(__name__)

GIVEAWAY_SCAN = "giveaway_scan"
EXPIRE_CHECK = "expire_check"
REMINDER_PREPARE = "reminder_prepare"
WISHLIST_SYNC = "wishlist_sync"
PRICE_SCAN = "price_scan"
NOTIFICATION_RETRY = "notification_retry"


@dataclass
class JobView:
    status: JobStatus
    next_run_time: datetime | None


@dataclass
class SchedulerStatus:
    enabled: bool
    running: bool
    started_at: datetime | None
    jobs: list[JobView]


class SchedulerService:
    """Wires the jobs into APScheduler. Every job: one instance at a time (max_instances=1),
    missed runs are merged (coalesce) and never dropped for being late."""

    def __init__(
        self,
        ctx: JobContext,
        runner: JobRunner | None = None,
        scheduler: BackgroundScheduler | None = None,
    ) -> None:
        self.ctx = ctx
        settings = ctx.settings
        self.runner = runner or JobRunner(
            max_attempts=settings.job_max_attempts,
            backoff_seconds=settings.job_retry_backoff_seconds,
            clock=ctx.clock,
        )
        self.scheduler = scheduler or BackgroundScheduler(timezone=UTC)
        self.started_at: datetime | None = None
        self._define_jobs()

    # -- job definitions ---------------------------------------------------------------

    def _define_jobs(self) -> None:
        ctx, s = self.ctx, self.ctx.settings
        reg = self.runner.register
        reg(
            GIVEAWAY_SCAN,
            "Scan Epic and GamerPower for free games and detect changes",
            s.giveaway_scan_interval_minutes,
            lambda: jobs.giveaway_scan(ctx),
        )
        reg(
            EXPIRE_CHECK,
            "Expire promotions whose end date has passed",
            s.expire_check_interval_minutes,
            lambda: jobs.expire_check(ctx),
        )
        reg(
            REMINDER_PREPARE,
            "Create and reschedule giveaway reminder rows",
            s.reminder_prepare_interval_minutes,
            lambda: jobs.reminder_prepare(ctx),
        )
        reg(
            WISHLIST_SYNC,
            "Import the Steam wishlist",
            s.wishlist_sync_interval_minutes,
            (lambda: jobs.wishlist_sync(ctx)) if ctx.wishlist_source else None,
            "no wishlist source: the Steam wishlist endpoint is not verified yet",
        )
        reg(
            PRICE_SCAN,
            "Fetch Steam prices for wishlist items and detect changes",
            s.price_scan_interval_minutes,
            (lambda: jobs.price_scan(ctx)) if ctx.price_adapter else None,
            "no price adapter configured",
        )
        reg(
            NOTIFICATION_RETRY,
            "Deliver and retry notifications",
            s.notification_retry_interval_minutes,
            ctx.notification_worker,
            "notification delivery arrives in Phase 6",
        )

    def _first_runs(self, now: datetime) -> dict[str, datetime]:
        """Per-job first run, so a restart does not hammer the sources again."""
        s = self.ctx.settings
        delay = timedelta(seconds=s.scheduler_startup_delay_seconds)
        giveaway_last: datetime | None = None
        price_last: datetime | None = None
        try:
            with session_scope(self.ctx.session_factory) as session:
                logs = ScanLogRepository(session)
                successes = [logs.latest_success(a.source) for a in self.ctx.adapters]
                if successes and all(successes):
                    giveaway_last = min(
                        entry.started_at for entry in successes if entry is not None
                    )
                price_last = PriceHistoryRepository(session).latest_observation_time()
        except Exception:
            logger.warning("Could not read scan history; starting jobs soon", exc_info=True)

        return {
            GIVEAWAY_SCAN: first_run_time(
                now, timedelta(minutes=s.giveaway_scan_interval_minutes), giveaway_last, delay
            ),
            PRICE_SCAN: first_run_time(
                now, timedelta(minutes=s.price_scan_interval_minutes), price_last, delay
            ),
            EXPIRE_CHECK: now + delay,
            REMINDER_PREPARE: now + delay,
            WISHLIST_SYNC: now + timedelta(minutes=s.wishlist_sync_interval_minutes),
            NOTIFICATION_RETRY: now + delay,
        }

    # -- lifecycle ---------------------------------------------------------------------

    def start(self, paused: bool = False) -> None:
        """Schedule every enabled job and start the background thread. paused=True schedules
        without running anything (used by tests)."""
        if self.scheduler.running:
            return
        now = self.ctx.clock()
        first_runs = self._first_runs(now)
        for job in self.runner.statuses():
            if not job.enabled or job.interval_minutes is None:
                logger.info("Job %s not scheduled: %s", job.name, job.disabled_reason)
                continue
            self.scheduler.add_job(
                self.runner.run,
                trigger=IntervalTrigger(minutes=job.interval_minutes, timezone=UTC),
                args=[job.name],
                id=job.name,
                name=job.name,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=None,
                replace_existing=True,
                next_run_time=first_runs[job.name],
            )
            logger.info(
                "Job %s scheduled every %d min, first run at %s",
                job.name,
                job.interval_minutes,
                first_runs[job.name].isoformat(),
            )
        self.scheduler.start(paused=paused)
        self.started_at = now

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    @property
    def running(self) -> bool:
        return bool(self.scheduler.running)

    def run_now(self, name: str) -> RunResult:
        return self.runner.run(name)

    def status(self) -> SchedulerStatus:
        views = []
        for job_status in self.runner.statuses():
            scheduled = self.scheduler.get_job(job_status.name) if self.running else None
            next_run = getattr(scheduled, "next_run_time", None) if scheduled else None
            views.append(JobView(job_status, next_run))
        return SchedulerStatus(
            enabled=True, running=self.running, started_at=self.started_at, jobs=views
        )
