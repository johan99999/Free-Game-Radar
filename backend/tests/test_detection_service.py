from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.models import AdapterFetch, NormalizedPromotion, ScanResult, SupportStatus
from app.adapters.runner import run_scan
from app.models import Game, Promotion
from app.models.enums import (
    Platform,
    PromotionStatus,
    PromotionType,
    ReminderStatus,
    ScanStatus,
)
from app.repositories.reminders import ReminderRepository
from app.repositories.scan_logs import ScanLogRepository
from app.repositories.users import UserRepository
from app.services.detection import ChangeKind, GameDetectionService

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def item(**overrides: object) -> NormalizedPromotion:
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


def scan(
    items: list[NormalizedPromotion],
    status: ScanStatus = ScanStatus.SUCCESS,
    source: str = "epic",
) -> ScanResult:
    return ScanResult(
        source=source, status=status, started_at=NOW, finished_at=NOW, items=items
    )


def run(session: Session, items, now: datetime = NOW, **kwargs):
    return GameDetectionService(session).process_scan(scan(items, **kwargs), now)


def games(session: Session) -> list[Game]:
    return list(session.scalars(select(Game)))


def promos(session: Session) -> list[Promotion]:
    return list(session.scalars(select(Promotion).order_by(Promotion.id)))


def test_new_game_and_promotion(session: Session) -> None:
    report = run(session, [item()])
    [change] = report.changes
    assert change.kind == ChangeKind.NEW
    assert change.title == "Game One"
    assert len(games(session)) == 1
    [promo] = promos(session)
    assert promo.status == PromotionStatus.ACTIVE
    assert promo.end_date_exact is True
    assert ScanLogRepository(session).latest_success("epic") is not None


def test_same_data_twice_is_existing(session: Session) -> None:
    run(session, [item()])
    [change] = run(session, [item()]).changes
    assert change.kind == ChangeKind.EXISTING
    assert change.changed_fields == ()
    assert len(promos(session)) == 1


def test_new_promotion_window_for_an_existing_game(session: Session) -> None:
    run(session, [item()])
    later_window = item(start_date=NOW + 10 * DAY, end_date=NOW + 17 * DAY)
    report = run(session, [item(), later_window])
    assert [c.kind for c in report.changes] == [ChangeKind.EXISTING, ChangeKind.NEW]
    assert len(games(session)) == 1
    assert len(promos(session)) == 2


def test_price_change_is_an_update(session: Session) -> None:
    run(session, [item()])
    [change] = run(session, [item(original_price_minor=16599900, currency="IDR")]).changes
    assert change.kind == ChangeKind.UPDATED
    assert "original_price_minor" in change.changed_fields
    assert "currency" in change.changed_fields


def test_extended_promotion(session: Session) -> None:
    run(session, [item()])
    [change] = run(session, [item(end_date=NOW + 5 * DAY)]).changes
    assert change.kind == ChangeKind.UPDATED
    assert change.changed_fields == ("end_date",)
    assert change.previous_end_date == NOW + 3 * DAY
    assert change.end_date == NOW + 5 * DAY
    assert change.end_extended is True
    assert change.ended_earlier is False


def test_promotion_that_ends_earlier_than_expected(session: Session) -> None:
    run(session, [item()])
    [change] = run(session, [item(end_date=NOW + DAY)]).changes
    assert change.kind == ChangeKind.UPDATED
    assert change.ended_earlier is True
    assert change.end_extended is False


def test_end_date_exactness_change_is_an_update(session: Session) -> None:
    run(session, [item(end_date_exact=False)])
    [change] = run(session, [item(end_date_exact=True)]).changes
    assert change.kind == ChangeKind.UPDATED
    assert change.changed_fields == ("end_date_exact",)


def test_expires_when_end_date_passes_even_if_the_scan_failed(session: Session) -> None:
    run(session, [item(end_date=NOW + timedelta(hours=1))])
    report = run(session, [], now=NOW + timedelta(hours=2), status=ScanStatus.FAILED)
    [change] = report.changes
    assert change.kind == ChangeKind.EXPIRED
    assert change.reason == "end date passed"
    assert promos(session)[0].status == PromotionStatus.EXPIRED


def test_absent_from_a_successful_scan_means_expired(session: Session) -> None:
    run(session, [item()])
    [change] = run(session, []).changes
    assert change.kind == ChangeKind.EXPIRED
    assert "ended earlier than expected" in (change.reason or "")
    assert promos(session)[0].status == PromotionStatus.EXPIRED


def test_failed_or_partial_scans_never_expire_by_absence(session: Session) -> None:
    run(session, [item()])
    assert run(session, [], status=ScanStatus.FAILED).changes == []
    assert run(session, [], status=ScanStatus.PARTIAL).changes == []
    assert promos(session)[0].status == PromotionStatus.ACTIVE


def test_absence_only_expires_promotions_of_the_same_source(session: Session) -> None:
    gp = item(
        platform=Platform.STEAM,
        platform_game_id="gamerpower-1",
        source="gamerpower",
        start_date=None,
        end_date=None,
        end_date_exact=False,
    )
    run(session, [item()])
    run(session, [gp], source="gamerpower")
    report = run(session, [])  # a successful, empty Epic scan
    assert [c.source for c in report.changes] == ["epic"]
    statuses = {p.source: p.status for p in promos(session)}
    assert statuses == {"epic": PromotionStatus.EXPIRED, "gamerpower": PromotionStatus.ACTIVE}


def test_duplicate_items_in_one_response(session: Session) -> None:
    report = run(session, [item(), item()])
    assert [c.kind for c in report.changes] == [ChangeKind.NEW, ChangeKind.EXISTING]
    assert len(promos(session)) == 1


def test_title_capitalisation_does_not_create_a_second_game(session: Session) -> None:
    run(session, [item(title="Mark of the Deep")])
    [change] = run(session, [item(title="MARK OF THE DEEP")]).changes
    assert change.kind == ChangeKind.EXISTING
    [game] = games(session)
    assert game.title == "MARK OF THE DEEP"


def test_identity_is_the_platform_id_not_the_title(session: Session) -> None:
    run(session, [item(platform_game_id="a", title="Same Title")])
    run(session, [item(platform_game_id="b", title="Same Title")])
    assert len(games(session)) == 2


class FakeAdapter:
    source = "epic"
    support_status = SupportStatus.PARTIAL
    allowed_hosts = frozenset({"store.epicgames.com"})
    allowed_image_hosts = frozenset({"cdn1.epicgames.com"})

    def __init__(self, fetch: AdapterFetch) -> None:
        self._fetch = fetch

    def fetch_free_games(self) -> AdapterFetch:
        return self._fetch


def test_malformed_items_never_reach_the_database(session: Session) -> None:
    bad = item(platform_game_id="bad", title="")
    adapter = FakeAdapter(AdapterFetch(items=[item(), bad], dropped=1, requests_total=1))
    result = run_scan(adapter)
    assert result.status == ScanStatus.PARTIAL
    report = GameDetectionService(session).process_scan(result, NOW)
    assert [c.title for c in report.changes] == ["Game One"]
    assert len(games(session)) == 1


def test_already_expired_newcomers_are_ignored(session: Session) -> None:
    report = run(session, [item(end_date=NOW - timedelta(hours=1))])
    assert report.changes == []
    assert report.ignored_expired == 1
    assert games(session) == []


def test_source_reporting_expired_marks_it_expired(session: Session) -> None:
    run(session, [item()])
    [change] = run(session, [item(status=PromotionStatus.EXPIRED)]).changes
    assert change.kind == ChangeKind.EXPIRED


def test_expiry_cancels_pending_reminders(session: Session) -> None:
    user = UserRepository(session).get_or_create_default()
    run(session, [item()])
    [promo] = promos(session)
    reminder, _ = ReminderRepository(session).add_if_missing(user.id, promo.id, 60, NOW + DAY)
    run(session, [])
    assert reminder.status == ReminderStatus.SKIPPED


def test_a_relisted_promotion_is_an_update(session: Session) -> None:
    run(session, [item()])
    run(session, [])  # disappears -> expired
    [change] = run(session, [item()]).changes
    assert change.kind == ChangeKind.UPDATED
    assert "status" in change.changed_fields
    assert promos(session)[0].status == PromotionStatus.ACTIVE


def test_scan_is_logged_with_its_status(session: Session) -> None:
    run(session, [item()], status=ScanStatus.PARTIAL)
    assert ScanLogRepository(session).latest_success("epic") is None  # PARTIAL is not success
    run(session, [item()])
    assert ScanLogRepository(session).latest_success("epic") is not None
