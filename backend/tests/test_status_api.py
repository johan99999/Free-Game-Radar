from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

import app.models  # noqa: F401  (registers all models on Base.metadata)
from app.core.config import Settings
from app.db.base import Base
from app.db.session import session_scope
from app.main import create_app
from app.models.enums import Platform, PromotionStatus, PromotionType, ScanStatus
from app.repositories.games import GameRepository
from app.repositories.promotions import PromotionData, PromotionRepository
from app.repositories.reminders import ReminderRepository
from app.repositories.scan_logs import ScanLogRepository
from app.repositories.users import UserRepository

NOW = datetime.now(UTC)


def make_client(scheduler_enabled: bool = False, create_tables: bool = True):
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite://",
        scheduler_enabled=scheduler_enabled,
    )
    application = create_app(settings)
    if create_tables:
        Base.metadata.create_all(application.state.engine)
    return TestClient(application), application


def test_status_of_an_empty_system() -> None:
    client, _ = make_client()
    response = client.get("/api/status")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["scheduler"] == {"enabled": False, "running": False, "started_at": None, "jobs": []}
    assert body["sources"] == []
    assert (body["open_promotions"], body["pending_reminders"], body["due_reminders"]) == (0, 0, 0)


def test_status_reports_scans_promotions_and_reminders_from_the_database() -> None:
    client, application = make_client()
    with session_scope(application.state.session_factory) as session:
        scans = ScanLogRepository(session)
        ok = scans.start("epic", NOW - timedelta(hours=2))
        scans.finish(ok, ScanStatus.SUCCESS, NOW - timedelta(hours=2), items_found=3)
        bad = scans.start("epic", NOW - timedelta(minutes=5))
        scans.finish(bad, ScanStatus.FAILED, NOW - timedelta(minutes=5), error="timeout")

        game, _ = GameRepository(session).upsert(Platform.EPIC, "g1", "Game")
        promo, _ = PromotionRepository(session).upsert(
            game.id,
            PromotionData(
                promotion_type=PromotionType.FREE_TO_KEEP,
                source="epic",
                is_free=True,
                status=PromotionStatus.ACTIVE,
                end_date=NOW + timedelta(days=2),
                end_date_exact=True,
            ),
        )
        user = UserRepository(session).get_or_create_default()
        reminders = ReminderRepository(session)
        reminders.add_if_missing(user.id, promo.id, 60, NOW - timedelta(minutes=1))  # due
        reminders.add_if_missing(user.id, promo.id, 30, NOW + timedelta(hours=1))  # later

    body = client.get("/api/status").json()
    [source] = body["sources"]
    assert source["source"] == "epic"
    assert source["last_scan_status"] == "FAILED"  # the most recent scan failed...
    assert source["last_scan_error"] == "timeout"
    assert source["last_success_at"] is not None  # ...but an earlier one succeeded
    assert (body["open_promotions"], body["pending_reminders"], body["due_reminders"]) == (1, 2, 1)


def test_status_lists_scheduler_jobs_when_enabled() -> None:
    client, _ = make_client(scheduler_enabled=True)
    body = client.get("/api/status").json()
    assert body["scheduler"]["enabled"] is True
    assert body["scheduler"]["running"] is False  # nothing started it in this test
    jobs = {job["name"]: job for job in body["scheduler"]["jobs"]}
    assert jobs["giveaway_scan"]["enabled"] is True
    assert jobs["giveaway_scan"]["interval_minutes"] == 30
    assert jobs["wishlist_sync"]["enabled"] is False
    assert jobs["wishlist_sync"]["disabled_reason"]
    assert {s["source"] for s in body["sources"]} == {"epic", "gamerpower"}


def test_status_shows_what_a_job_run_did() -> None:
    client, application = make_client(scheduler_enabled=True)
    application.state.scheduler.run_now("expire_check")
    jobs = {j["name"]: j for j in client.get("/api/status").json()["scheduler"]["jobs"]}
    job = jobs["expire_check"]
    assert job["runs"] == 1
    assert job["last_status"] == "SUCCESS"
    assert job["last_counts"] == {"expired": 0}
    assert job["last_duration_seconds"] is not None


def test_status_without_migrations_is_a_503_not_a_crash() -> None:
    client, _ = make_client(create_tables=False)
    response = client.get("/api/status")
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["database"] == "error"


def test_health_reports_the_scheduler_state() -> None:
    disabled, _ = make_client(scheduler_enabled=False)
    assert disabled.get("/health").json()["scheduler"] == "disabled"
    stopped, _ = make_client(scheduler_enabled=True)
    assert stopped.get("/health").json()["scheduler"] == "stopped"
