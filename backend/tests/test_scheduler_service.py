from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import Engine

from app.adapters.http import Throttle
from app.adapters.models import AdapterFetch, SupportStatus
from app.adapters.steam_price import SteamPriceAdapter
from app.core.config import Settings
from app.db.session import create_session_factory, session_scope
from app.models.enums import Platform, ScanStatus
from app.repositories.games import GameRepository
from app.repositories.price_history import PriceHistoryRepository
from app.repositories.scan_logs import ScanLogRepository
from app.scheduler.jobs import JobContext
from app.scheduler.service import (
    EXPIRE_CHECK,
    GIVEAWAY_SCAN,
    NOTIFICATION_RETRY,
    PRICE_SCAN,
    REMINDER_PREPARE,
    WISHLIST_SYNC,
    SchedulerService,
)
from app.scheduler.status import RunStatus

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class FakeAdapter:
    support_status = SupportStatus.PARTIAL
    allowed_hosts = frozenset({"store.epicgames.com"})
    allowed_image_hosts = frozenset({"cdn1.epicgames.com"})

    def __init__(self, source: str) -> None:
        self.source = source

    def fetch_free_games(self) -> AdapterFetch:
        return AdapterFetch(requests_total=1)


def make_service(engine: Engine, with_price: bool = True, **settings: object) -> SchedulerService:
    price = None
    if with_price:
        price = SteamPriceAdapter(
            httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
            throttle=Throttle(0),
            sleep=lambda _: None,
        )
    ctx = JobContext(
        settings=Settings(_env_file=None, **settings),  # type: ignore[arg-type]
        session_factory=create_session_factory(engine),
        adapters=[FakeAdapter("epic"), FakeAdapter("gamerpower")],
        price_adapter=price,
        clock=lambda: NOW,
    )
    return SchedulerService(ctx)


@pytest.fixture
def service(engine: Engine) -> Iterator[SchedulerService]:
    svc = make_service(engine)
    yield svc
    svc.shutdown()


def jobs_by_id(svc: SchedulerService) -> dict:
    return {job.id: job for job in svc.scheduler.get_jobs()}


def test_all_six_jobs_are_defined_and_unavailable_ones_say_why(service: SchedulerService) -> None:
    by_name = {s.name: s for s in service.runner.statuses()}
    assert set(by_name) == {
        GIVEAWAY_SCAN,
        EXPIRE_CHECK,
        REMINDER_PREPARE,
        WISHLIST_SYNC,
        PRICE_SCAN,
        NOTIFICATION_RETRY,
    }
    assert by_name[GIVEAWAY_SCAN].enabled is True
    assert by_name[PRICE_SCAN].enabled is True
    assert by_name[WISHLIST_SYNC].enabled is False
    assert "not verified" in (by_name[WISHLIST_SYNC].disabled_reason or "")
    assert by_name[NOTIFICATION_RETRY].enabled is False
    assert "Phase 6" in (by_name[NOTIFICATION_RETRY].disabled_reason or "")


def test_only_enabled_jobs_are_scheduled(service: SchedulerService) -> None:
    service.start(paused=True)
    assert set(jobs_by_id(service)) == {GIVEAWAY_SCAN, EXPIRE_CHECK, REMINDER_PREPARE, PRICE_SCAN}


def test_price_scan_is_not_scheduled_without_a_price_adapter(engine: Engine) -> None:
    svc = make_service(engine, with_price=False)
    try:
        svc.start(paused=True)
        assert PRICE_SCAN not in jobs_by_id(svc)
        assert svc.runner.status(PRICE_SCAN).enabled is False
    finally:
        svc.shutdown()


def test_every_job_is_protected_against_overlap_and_missed_runs(
    service: SchedulerService,
) -> None:
    service.start(paused=True)
    for job in service.scheduler.get_jobs():
        assert job.max_instances == 1  # never two copies of the same job at once
        assert job.coalesce is True  # a backlog of missed runs becomes one run
        assert job.misfire_grace_time is None  # late runs still happen (e.g. after sleep)


def test_intervals_are_configurable(engine: Engine) -> None:
    svc = make_service(
        engine,
        giveaway_scan_interval_minutes=45,
        price_scan_interval_minutes=120,
        expire_check_interval_minutes=2,
        reminder_prepare_interval_minutes=3,
    )
    try:
        svc.start(paused=True)
        jobs = jobs_by_id(svc)
        assert jobs[GIVEAWAY_SCAN].trigger.interval == timedelta(minutes=45)
        assert jobs[PRICE_SCAN].trigger.interval == timedelta(minutes=120)
        assert jobs[EXPIRE_CHECK].trigger.interval == timedelta(minutes=2)
        assert jobs[REMINDER_PREPARE].trigger.interval == timedelta(minutes=3)
    finally:
        svc.shutdown()


def test_first_runs_are_soon_when_there_is_no_history(service: SchedulerService) -> None:
    service.start(paused=True)
    jobs = jobs_by_id(service)
    assert jobs[GIVEAWAY_SCAN].next_run_time == NOW + timedelta(seconds=10)
    assert jobs[PRICE_SCAN].next_run_time == NOW + timedelta(seconds=10)


def seed_scan(engine: Engine, source: str, minutes_ago: int, status: ScanStatus) -> None:
    with session_scope(create_session_factory(engine)) as session:
        repo = ScanLogRepository(session)
        started = NOW - timedelta(minutes=minutes_ago)
        log = repo.start(source, started)
        repo.finish(log, status, started + timedelta(seconds=5))


def test_a_restart_does_not_rescan_sources_that_were_just_scanned(engine: Engine) -> None:
    seed_scan(engine, "epic", 10, ScanStatus.SUCCESS)
    seed_scan(engine, "gamerpower", 20, ScanStatus.SUCCESS)
    svc = make_service(engine)  # default 30 minute interval
    try:
        svc.start(paused=True)
        # The OLDEST success counts: gamerpower was scanned 20 minutes ago, so 10 minutes left.
        assert jobs_by_id(svc)[GIVEAWAY_SCAN].next_run_time == NOW + timedelta(minutes=10)
    finally:
        svc.shutdown()


def test_a_source_that_never_succeeded_is_scanned_soon_after_restart(engine: Engine) -> None:
    seed_scan(engine, "epic", 10, ScanStatus.SUCCESS)
    seed_scan(engine, "gamerpower", 10, ScanStatus.FAILED)
    svc = make_service(engine)
    try:
        svc.start(paused=True)
        assert jobs_by_id(svc)[GIVEAWAY_SCAN].next_run_time == NOW + timedelta(seconds=10)
    finally:
        svc.shutdown()


def test_price_scan_waits_after_a_recent_observation(engine: Engine) -> None:
    with session_scope(create_session_factory(engine)) as session:
        game, _ = GameRepository(session).upsert(Platform.STEAM, "730", "Game")
        PriceHistoryRepository(session).add(
            game.id, 100, "IDR", "ID", "steam", NOW - timedelta(hours=1)
        )
    svc = make_service(engine)  # default 6 hour interval
    try:
        svc.start(paused=True)
        assert jobs_by_id(svc)[PRICE_SCAN].next_run_time == NOW + timedelta(hours=5)
    finally:
        svc.shutdown()


def test_start_is_idempotent_and_shutdown_is_safe(service: SchedulerService) -> None:
    assert service.running is False
    service.start(paused=True)
    service.start(paused=True)  # a second start must not duplicate jobs
    assert len(service.scheduler.get_jobs()) == 4
    assert service.running is True
    service.shutdown()
    service.shutdown()
    assert service.running is False


def test_status_reports_next_runs_and_job_results(service: SchedulerService) -> None:
    before = service.status()
    assert before.running is False
    assert all(view.next_run_time is None for view in before.jobs)
    service.start(paused=True)
    after = service.status()
    assert after.running is True
    assert after.started_at == NOW
    scheduled = {v.status.name: v.next_run_time for v in after.jobs}
    assert scheduled[GIVEAWAY_SCAN] is not None
    assert scheduled[WISHLIST_SYNC] is None  # not scheduled


def test_run_now_executes_a_job_and_records_it(service: SchedulerService) -> None:
    result = service.run_now(EXPIRE_CHECK)
    assert result.status == RunStatus.SUCCESS
    status = service.runner.status(EXPIRE_CHECK)
    assert status.runs == 1
    assert status.last_counts == {"expired": 0}


def test_disabled_jobs_cannot_be_run(service: SchedulerService) -> None:
    assert service.run_now(NOTIFICATION_RETRY).status == RunStatus.SKIPPED
