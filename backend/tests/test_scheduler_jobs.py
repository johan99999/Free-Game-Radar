import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Engine, select

from app.adapters.http import Throttle
from app.adapters.models import AdapterFetch, NormalizedPromotion, ScanResult, SupportStatus
from app.adapters.steam_price import SteamPriceAdapter
from app.core.config import Settings
from app.db.session import create_session_factory, session_scope
from app.models import Game, PriceHistory, Promotion, WishlistItem
from app.models.enums import Platform, PromotionStatus, PromotionType, ScanStatus
from app.repositories.games import GameRepository
from app.repositories.promotions import PromotionData, PromotionRepository
from app.repositories.scan_logs import ScanLogRepository
from app.repositories.users import UserRepository
from app.repositories.wishlist import WishlistRepository
from app.scheduler import jobs
from app.scheduler.jobs import JobContext
from app.scheduler.status import RunStatus
from app.services.detection import GameDetectionService
from app.services.wishlist_sync import WishlistEntry

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
FIXTURE = Path(__file__).parent / "fixtures" / "steam_price_1850570_idr_sale.json"


def promo(**overrides: object) -> NormalizedPromotion:
    fields: dict[str, object] = {
        "platform": Platform.EPIC,
        "platform_game_id": "g1",
        "title": "Game One",
        "promotion_type": PromotionType.FREE_TO_KEEP,
        "status": PromotionStatus.ACTIVE,
        "is_free": True,
        "source": "epic",
        "store_url": "https://store.epicgames.com/en-US/free-games",
        "start_date": NOW - DAY,
        "end_date": NOW + 3 * DAY,
        "end_date_exact": True,
        "current_price_minor": 0,
    }
    fields.update(overrides)
    return NormalizedPromotion(**fields)  # type: ignore[arg-type]


class FakeAdapter:
    support_status = SupportStatus.PARTIAL
    allowed_hosts = frozenset({"store.epicgames.com"})
    allowed_image_hosts = frozenset({"cdn1.epicgames.com"})

    def __init__(self, source: str, items=None, crash: Exception | None = None) -> None:
        self.source = source
        self.items = items or []
        self.crash = crash

    def fetch_free_games(self) -> AdapterFetch:
        if self.crash is not None:
            raise self.crash
        return AdapterFetch(items=list(self.items), requests_total=1)


def make_ctx(
    engine: Engine,
    adapters=(),
    price_adapter=None,
    wishlist_source=None,
    clock=None,
    **s,
):
    settings = Settings(_env_file=None, scheduler_enabled=False, **s)
    return JobContext(
        settings=settings,
        session_factory=create_session_factory(engine),
        adapters=list(adapters),
        price_adapter=price_adapter,
        wishlist_source=wishlist_source,
        clock=clock or (lambda: NOW),
    )


# ---- giveaway scan ----


def test_giveaway_scan_counts_new_then_existing(engine: Engine) -> None:
    ctx = make_ctx(engine, [FakeAdapter("epic", [promo()])])
    first = jobs.giveaway_scan(ctx)
    assert first.status == RunStatus.SUCCESS
    assert first.counts["games_found"] == 1
    assert (first.counts["new"], first.counts["updated"], first.counts["existing"]) == (1, 0, 0)
    second = jobs.giveaway_scan(ctx)
    assert (second.counts["new"], second.counts["existing"]) == (0, 1)
    with session_scope(ctx.session_factory) as session:
        assert len(session.scalars(select(Promotion)).all()) == 1
        latest = ScanLogRepository(session).latest("epic")
        assert latest is not None
        assert latest.status == ScanStatus.SUCCESS


def test_giveaway_scan_counts_updates(engine: Engine) -> None:
    jobs.giveaway_scan(make_ctx(engine, [FakeAdapter("epic", [promo()])]))
    changed = FakeAdapter("epic", [promo(end_date=NOW + 5 * DAY)])
    outcome = jobs.giveaway_scan(make_ctx(engine, [changed]))
    assert outcome.counts["updated"] == 1


def test_one_crashing_source_does_not_stop_the_others(engine: Engine) -> None:
    crashy = FakeAdapter("crashy", crash=RuntimeError("boom"))
    healthy = FakeAdapter("epic", [promo()])
    outcome = jobs.giveaway_scan(make_ctx(engine, [crashy, healthy]))
    assert outcome.status == RunStatus.PARTIAL
    assert outcome.counts["sources"] == 2
    assert outcome.counts["sources_failed"] == 1
    assert outcome.counts["new"] == 1  # the healthy source was still processed and saved


def test_every_source_failing_is_a_failed_job(engine: Engine) -> None:
    adapters = [
        FakeAdapter("a", crash=RuntimeError("x")),
        FakeAdapter("b", crash=RuntimeError("y")),
    ]
    assert jobs.giveaway_scan(make_ctx(engine, adapters)).status == RunStatus.FAILED


def test_a_database_failure_for_one_source_does_not_stop_the_rest(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = GameDetectionService.process_scan

    def flaky(self: GameDetectionService, result: ScanResult, now: datetime | None = None):
        if result.source == "bad":
            raise RuntimeError("database exploded")
        return original(self, result, now)

    monkeypatch.setattr(GameDetectionService, "process_scan", flaky)
    adapters = [FakeAdapter("bad", [promo(platform_game_id="x")]), FakeAdapter("epic", [promo()])]
    outcome = jobs.giveaway_scan(make_ctx(engine, adapters))
    assert outcome.status == RunStatus.PARTIAL
    assert outcome.counts["save_failures"] == 1
    assert outcome.counts["new"] == 1


def test_no_adapters_is_a_successful_noop(engine: Engine) -> None:
    assert jobs.giveaway_scan(make_ctx(engine)).status == RunStatus.SUCCESS


# ---- expiry ----


def seed_promotion(engine: Engine, end: datetime, exact: bool = True) -> int:
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        game, _ = GameRepository(session).upsert(Platform.EPIC, "g1", "Game One")
        created, _ = PromotionRepository(session).upsert(
            game.id,
            PromotionData(
                promotion_type=PromotionType.FREE_TO_KEEP,
                source="epic",
                is_free=True,
                status=PromotionStatus.ACTIVE,
                start_date=NOW - 10 * DAY,
                end_date=end,
                end_date_exact=exact,
            ),
            now=NOW,
        )
        return created.id


def test_expire_check_expires_ended_promotions_once(engine: Engine) -> None:
    seed_promotion(engine, NOW - timedelta(hours=1))
    ctx = make_ctx(engine)
    assert jobs.expire_check(ctx).counts == {"expired": 1}
    assert jobs.expire_check(ctx).counts == {"expired": 0}
    with session_scope(ctx.session_factory) as session:
        assert session.scalars(select(Promotion)).one().status == PromotionStatus.EXPIRED


def test_expire_check_leaves_running_promotions_alone(engine: Engine) -> None:
    seed_promotion(engine, NOW + DAY)
    assert jobs.expire_check(make_ctx(engine)).counts == {"expired": 0}


# ---- reminder preparation ----


def test_reminder_prepare_creates_rows_once_even_after_a_restart(engine: Engine) -> None:
    seed_promotion(engine, NOW + 3 * DAY)
    first = jobs.reminder_prepare(make_ctx(engine))
    assert first.counts["created"] == 4
    assert first.counts["due_now"] == 0
    # "Restart": a brand new context over the same database must not duplicate anything.
    second = jobs.reminder_prepare(make_ctx(engine))
    assert (second.counts["created"], second.counts["unchanged"]) == (0, 4)


def test_reminder_prepare_reports_what_is_due(engine: Engine) -> None:
    seed_promotion(engine, NOW + 3 * DAY)
    jobs.reminder_prepare(make_ctx(engine))
    later = NOW + 2 * DAY + timedelta(minutes=1)  # just past the 24h-before reminder
    outcome = jobs.reminder_prepare(make_ctx(engine, clock=lambda: later))
    assert outcome.counts["due_now"] == 1


def test_approximate_end_dates_prepare_no_reminders(engine: Engine) -> None:
    seed_promotion(engine, NOW + 3 * DAY, exact=False)
    outcome = jobs.reminder_prepare(make_ctx(engine))
    assert outcome.counts["created"] == 0
    assert outcome.counts["no_reminders"] == 1


# ---- wishlist sync ----


class FakeWishlistSource:
    def __init__(self, entries=None, error: Exception | None = None) -> None:
        self.entries = entries or []
        self.error = error

    def fetch(self, steam_id: str) -> list[WishlistEntry]:
        if self.error:
            raise self.error
        return self.entries


def set_steam_id(engine: Engine, steam_id: str) -> None:
    with session_scope(create_session_factory(engine)) as session:
        UserRepository(session).get_or_create_default().steam_id = steam_id


def test_wishlist_sync_without_a_source_is_skipped(engine: Engine) -> None:
    assert jobs.wishlist_sync(make_ctx(engine)).status == RunStatus.SKIPPED


def test_wishlist_sync_without_a_steam_id_is_skipped(engine: Engine) -> None:
    outcome = jobs.wishlist_sync(make_ctx(engine, wishlist_source=FakeWishlistSource()))
    assert outcome.status == RunStatus.SKIPPED
    assert "Steam ID" in (outcome.message or "")


def test_wishlist_sync_adds_missing_items_only(engine: Engine) -> None:
    set_steam_id(engine, "76561190000000000")
    source = FakeWishlistSource(
        [
            WishlistEntry("1850570", "Some Game"),
            WishlistEntry("570", "Dota 2"),
            WishlistEntry("x", "?"),
        ]
    )
    ctx = make_ctx(engine, wishlist_source=source)
    first = jobs.wishlist_sync(ctx)
    assert first.counts == {"added": 2, "already_present": 0, "invalid": 1}
    second = jobs.wishlist_sync(ctx)
    assert second.counts == {"added": 0, "already_present": 2, "invalid": 1}
    with session_scope(ctx.session_factory) as session:
        items = session.scalars(select(WishlistItem)).all()
        assert {i.steam_app_id for i in items} == {"1850570", "570"}


def test_wishlist_source_errors_propagate_to_the_runner(engine: Engine) -> None:
    set_steam_id(engine, "76561190000000000")
    source = FakeWishlistSource(error=RuntimeError("private profile"))
    ctx = make_ctx(engine, wishlist_source=source)
    with pytest.raises(RuntimeError):
        jobs.wishlist_sync(ctx)


# ---- price scan ----


def real_payload(final: int = 13499900, discount: int = 75) -> dict:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    overview = payload["1850570"]["data"]["price_overview"]
    overview["final"] = final
    overview["discount_percent"] = discount
    return payload


def make_price_adapter(handler, at: datetime = NOW) -> SteamPriceAdapter:
    return SteamPriceAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)),
        throttle=Throttle(0),
        sleep=lambda _: None,
        clock=lambda: at,
    )


def track(engine: Engine, app_id: str = "1850570") -> int:
    with session_scope(create_session_factory(engine)) as session:
        user = UserRepository(session).get_or_create_default()
        game, _ = GameRepository(session).upsert(Platform.STEAM, app_id, f"App {app_id}")
        item, _ = WishlistRepository(session).add(user.id, game.id, app_id)
        return item.id


def test_price_scan_without_an_adapter_is_skipped(engine: Engine) -> None:
    assert jobs.price_scan(make_ctx(engine)).status == RunStatus.SKIPPED


def test_price_scan_with_nothing_tracked(engine: Engine) -> None:
    adapter = make_price_adapter(lambda request: httpx.Response(500))
    outcome = jobs.price_scan(make_ctx(engine, price_adapter=adapter))
    assert outcome.status == RunStatus.SUCCESS
    assert outcome.counts == {"apps": 0}


def test_price_scan_records_observations_and_detects_changes(engine: Engine) -> None:
    track(engine)
    first = make_price_adapter(lambda request: httpx.Response(200, json=real_payload()))
    outcome = jobs.price_scan(make_ctx(engine, price_adapter=first))
    assert outcome.status == RunStatus.SUCCESS
    assert (outcome.counts["quotes"], outcome.counts["events"]) == (1, 0)  # no baseline yet

    cheaper = make_price_adapter(
        lambda request: httpx.Response(200, json=real_payload(final=10000000, discount=81)),
        at=NOW + timedelta(hours=6),
    )
    second = jobs.price_scan(make_ctx(engine, price_adapter=cheaper))
    assert (second.counts["events"], second.counts["alerts"]) == (1, 1)  # a further drop
    with session_scope(create_session_factory(engine)) as session:
        rows = session.scalars(select(PriceHistory).order_by(PriceHistory.observed_at)).all()
        assert [r.price_minor for r in rows] == [13499900, 10000000]
        assert {(r.currency, r.region) for r in rows} == {("IDR", "ID")}


def test_price_scan_all_requests_failing_is_a_failed_job(engine: Engine) -> None:
    track(engine)
    adapter = make_price_adapter(lambda request: httpx.Response(500))
    assert jobs.price_scan(make_ctx(engine, price_adapter=adapter)).status == RunStatus.FAILED


def test_price_scan_one_failing_app_is_partial(engine: Engine) -> None:
    track(engine, "1850570")
    track(engine, "111")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["appids"] == "111":
            return httpx.Response(500)
        return httpx.Response(200, json=real_payload())

    outcome = jobs.price_scan(make_ctx(engine, price_adapter=make_price_adapter(handler)))
    assert outcome.status == RunStatus.PARTIAL
    assert (outcome.counts["quotes"], outcome.counts["errors"]) == (1, 1)


def test_price_scan_ignores_wishlist_items_without_a_steam_app_id(engine: Engine) -> None:
    with session_scope(create_session_factory(engine)) as session:
        user = UserRepository(session).get_or_create_default()
        game, _ = GameRepository(session).upsert(Platform.GOG, "x", "Manual Game")
        WishlistRepository(session).add(user.id, game.id)
    adapter = make_price_adapter(lambda request: httpx.Response(500))
    assert jobs.price_scan(make_ctx(engine, price_adapter=adapter)).counts == {"apps": 0}
    with session_scope(create_session_factory(engine)) as session:
        assert len(session.scalars(select(Game)).all()) == 1
