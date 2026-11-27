from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import PriceAlert, PriceHistory, WishlistItem
from app.models.enums import Platform
from app.repositories.games import GameRepository
from app.repositories.price_history import PriceHistoryRepository
from app.repositories.users import UserRepository
from app.repositories.wishlist import WishlistRepository
from app.services.price_tracker import (
    ExternalLow,
    InvalidObservationError,
    PriceEventKind,
    PriceLabel,
    PriceObservation,
    SteamPriceTrackerService,
)

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


class FakeExternal:
    def __init__(self, low: ExternalLow | None) -> None:
        self.low = low

    def lowest(self, game_id: int, currency: str, region: str) -> ExternalLow | None:
        return self.low


def setup(
    session: Session,
    target: int | None = None,
    external: FakeExternal | None = None,
    min_obs: int = 2,
    notifications: bool = True,
):
    user = UserRepository(session).get_or_create_default()
    game, _ = GameRepository(session).upsert(Platform.STEAM, "730", "Some Game")
    item, _ = WishlistRepository(session).add(user.id, game.id, "730", target)
    item.notification_enabled = notifications
    tracker = SteamPriceTrackerService(
        session, "IDR", "ID", external=external, min_observations_for_recorded_low=min_obs
    )
    return tracker, item


def obs(
    item: WishlistItem,
    price: int,
    day: int,
    original: int | None = None,
    currency: str = "IDR",
    region: str = "ID",
) -> PriceObservation:
    discount = None
    if original:
        discount = round(100 - price * 100 / original)
    return PriceObservation(
        game_id=item.game_id,
        price_minor=price,
        currency=currency,
        region=region,
        source="steam",
        observed_at=NOW + timedelta(days=day),
        original_price_minor=original,
        discount_percent=discount,
    )


def kinds(check) -> set[PriceEventKind]:
    return {e.kind for e in check.events}


def test_first_observation_has_no_events(session: Session) -> None:
    tracker, item = setup(session)
    check = tracker.observe(item, obs(item, 100000, 0))
    assert check.recorded is True
    assert check.events == []
    assert check.observation_count == 0
    assert any("first observation" in note for note in check.notes)


def test_a_price_drop(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 100000, 0))
    check = tracker.observe(item, obs(item, 80000, 1))
    assert kinds(check) == {PriceEventKind.PRICE_DROPPED}
    assert check.previous_price_minor == 100000
    assert [a.kind for a in check.alerts] == [PriceEventKind.PRICE_DROPPED]


def test_a_price_increase_is_reported_but_not_alerted(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 80000, 0))
    check = tracker.observe(item, obs(item, 100000, 1))
    assert kinds(check) == {PriceEventKind.PRICE_INCREASED}
    assert check.alerts == []


def test_a_new_discount_is_one_event_not_two(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 100000, 0, original=100000))
    check = tracker.observe(item, obs(item, 70000, 1, original=100000))
    assert kinds(check) == {PriceEventKind.DISCOUNT_STARTED}
    assert [a.kind for a in check.alerts] == [PriceEventKind.DISCOUNT_STARTED]


def test_a_deeper_discount_is_a_further_drop(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 100000, 0, original=100000))
    tracker.observe(item, obs(item, 70000, 1, original=100000))
    check = tracker.observe(item, obs(item, 50000, 2, original=100000))
    assert kinds(check) == {PriceEventKind.PRICE_DROPPED, PriceEventKind.RECORDED_LOW}


def test_the_end_of_a_sale(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 70000, 0, original=100000))
    check = tracker.observe(item, obs(item, 100000, 1, original=100000))
    assert kinds(check) == {PriceEventKind.DISCOUNT_ENDED}
    assert check.alerts == []


def test_recorded_low_needs_enough_history(session: Session) -> None:
    tracker, item = setup(session)  # default: at least 2 earlier observations
    tracker.observe(item, obs(item, 100000, 0))
    check = tracker.observe(item, obs(item, 80000, 1))
    assert PriceEventKind.RECORDED_LOW not in kinds(check)


def test_recorded_low_is_labelled_honestly(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 100000, 0))
    tracker.observe(item, obs(item, 90000, 1))
    check = tracker.observe(item, obs(item, 80000, 2))
    [low] = [e for e in check.events if e.kind == PriceEventKind.RECORDED_LOW]
    assert low.label == PriceLabel.RECORDED_LOWEST
    assert "not a verified all-time low" in low.detail
    assert low.previous_price_minor == 90000


def test_recorded_low_with_a_lower_history_requirement(session: Session) -> None:
    tracker, item = setup(session, min_obs=1)
    tracker.observe(item, obs(item, 100000, 0))
    check = tracker.observe(item, obs(item, 80000, 1))
    assert PriceEventKind.RECORDED_LOW in kinds(check)


def test_matching_the_recorded_low_is_not_a_new_low(session: Session) -> None:
    tracker, item = setup(session)
    for day, price in enumerate([100000, 80000, 90000]):
        tracker.observe(item, obs(item, price, day))
    check = tracker.observe(item, obs(item, 80000, 3))
    assert PriceEventKind.RECORDED_LOW not in kinds(check)


def test_there_is_no_all_time_low_label() -> None:
    labels = {label.value for label in PriceLabel}
    assert labels == {"Recorded Lowest", "External Historical Lowest"}
    assert not any("all-time" in value.lower() for value in labels)


def test_target_price_reached_once_per_crossing(session: Session) -> None:
    tracker, item = setup(session, target=80000)
    target = PriceEventKind.TARGET_PRICE_REACHED
    assert target not in kinds(tracker.observe(item, obs(item, 100000, 0)))
    assert target not in kinds(tracker.observe(item, obs(item, 90000, 1)))
    reached = tracker.observe(item, obs(item, 75000, 2))
    assert PriceEventKind.TARGET_PRICE_REACHED in kinds(reached)
    assert PriceEventKind.TARGET_PRICE_REACHED in {a.kind for a in reached.alerts}
    below_already = tracker.observe(item, obs(item, 70000, 3))
    assert PriceEventKind.TARGET_PRICE_REACHED not in kinds(below_already)


def test_target_price_on_the_first_observation(session: Session) -> None:
    tracker, item = setup(session, target=80000)
    check = tracker.observe(item, obs(item, 60000, 0))
    assert kinds(check) == {PriceEventKind.TARGET_PRICE_REACHED}


def test_recrossing_at_the_same_price_does_not_alert_twice(session: Session) -> None:
    tracker, item = setup(session, target=80000)
    tracker.observe(item, obs(item, 100000, 0))
    first = tracker.observe(item, obs(item, 75000, 1))
    tracker.observe(item, obs(item, 95000, 2))
    again = tracker.observe(item, obs(item, 75000, 3))
    assert PriceEventKind.TARGET_PRICE_REACHED in {a.kind for a in first.alerts}
    assert PriceEventKind.TARGET_PRICE_REACHED in kinds(again)  # detected...
    assert PriceEventKind.TARGET_PRICE_REACHED not in {a.kind for a in again.alerts}  # ...deduped


def test_target_is_not_compared_with_prices_in_another_currency(session: Session) -> None:
    tracker, item = setup(session, target=80000)
    check = tracker.observe(item, obs(item, 5, 0, currency="USD", region="US"))
    assert PriceEventKind.TARGET_PRICE_REACHED not in kinds(check)
    assert any("target price not evaluated" in note for note in check.notes)


def test_target_is_not_compared_with_another_region(session: Session) -> None:
    tracker, item = setup(session, target=80000)
    check = tracker.observe(item, obs(item, 50000, 0, currency="IDR", region="US"))
    assert PriceEventKind.TARGET_PRICE_REACHED not in kinds(check)
    assert any("target price not evaluated" in note for note in check.notes)


def test_currencies_have_independent_histories(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 15000000, 0))  # IDR
    usd_first = tracker.observe(item, obs(item, 500, 1, currency="USD", region="US"))
    assert usd_first.events == []  # no baseline in USD; not a "drop" from 15,000,000
    usd_drop = tracker.observe(item, obs(item, 400, 2, currency="USD", region="US"))
    assert kinds(usd_drop) == {PriceEventKind.PRICE_DROPPED}
    assert usd_drop.previous_price_minor == 500
    history = PriceHistoryRepository(session)
    low = history.recorded_low(item.game_id, "IDR", "ID")
    assert low is not None
    assert low.price_minor == 15000000


def test_regions_with_the_same_currency_have_independent_histories(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 100000, 0, region="ID"))
    other = tracker.observe(item, obs(item, 60000, 1, region="TR"))
    assert other.events == []
    assert other.observation_count == 0


def test_missing_external_data_is_stated_not_assumed(session: Session) -> None:
    tracker, item = setup(session)
    check = tracker.observe(item, obs(item, 100000, 0))
    assert any("no external historical data" in note for note in check.notes)
    tracker2, item2 = setup(session, external=FakeExternal(None))
    assert tracker2 is not tracker
    check2 = tracker2.observe(item2, obs(item2, 90000, 5))
    assert any("no data for this game" in note for note in check2.notes)


def test_price_at_the_external_historical_low(session: Session) -> None:
    low = ExternalLow(60000, "IDR", "ID", "ExampleHistory", NOW)
    tracker, item = setup(session, external=FakeExternal(low))
    tracker.observe(item, obs(item, 100000, 0))
    check = tracker.observe(item, obs(item, 55000, 1))
    [event] = [e for e in check.events if e.kind == PriceEventKind.AT_EXTERNAL_LOW]
    assert event.label == PriceLabel.EXTERNAL_HISTORICAL_LOWEST
    assert "ExampleHistory" in event.detail
    assert event in check.alerts


def test_external_low_in_another_currency_is_skipped(session: Session) -> None:
    low = ExternalLow(5, "USD", "US", "ExampleHistory", NOW)
    tracker, item = setup(session, external=FakeExternal(low))
    tracker.observe(item, obs(item, 100000, 0))
    check = tracker.observe(item, obs(item, 55000, 1))
    assert PriceEventKind.AT_EXTERNAL_LOW not in kinds(check)
    assert any("different currency/region" in note for note in check.notes)


def test_external_low_without_a_region_is_accepted(session: Session) -> None:
    low = ExternalLow(60000, "IDR", None, "ExampleHistory", NOW)
    tracker, item = setup(session, external=FakeExternal(low))
    tracker.observe(item, obs(item, 100000, 0))
    check = tracker.observe(item, obs(item, 55000, 1))
    assert PriceEventKind.AT_EXTERNAL_LOW in kinds(check)


def test_out_of_order_observations_are_recorded_without_events(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 100000, 5))
    check = tracker.observe(item, obs(item, 50000, 2))
    assert check.recorded is True
    assert check.events == []
    assert any("older than the latest" in note for note in check.notes)


def test_a_duplicate_observation_is_ignored(session: Session) -> None:
    tracker, item = setup(session)
    first = obs(item, 100000, 0)
    tracker.observe(item, first)
    second = tracker.observe(item, first)
    assert second.recorded is False
    assert len(list(session.scalars(select(PriceHistory)))) == 1


def test_history_keeps_currency_region_source_and_time(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 100000, 0))
    [row] = list(session.scalars(select(PriceHistory)))
    assert (row.currency, row.region, row.source) == ("IDR", "ID", "steam")
    assert row.observed_at == NOW


def test_notifications_disabled_still_records_but_raises_no_alerts(session: Session) -> None:
    tracker, item = setup(session, notifications=False)
    tracker.observe(item, obs(item, 100000, 0))
    check = tracker.observe(item, obs(item, 80000, 1))
    assert kinds(check) == {PriceEventKind.PRICE_DROPPED}
    assert check.alerts == []
    assert list(session.scalars(select(PriceAlert))) == []


def test_alerts_are_persisted_for_deduplication(session: Session) -> None:
    tracker, item = setup(session)
    tracker.observe(item, obs(item, 100000, 0))
    tracker.observe(item, obs(item, 80000, 1))
    [alert] = list(session.scalars(select(PriceAlert)))
    assert alert.dedupe_key.endswith("PRICE_DROPPED:80000")


@pytest.mark.parametrize(
    "overrides",
    [
        {"price_minor": -1},
        {"currency": "ID"},
        {"region": "IDN"},
        {"observed_at": datetime(2026, 11, 20, 12, 0)},
        {"discount_percent": 150},
        {"game_id": 9999},
    ],
)
def test_invalid_observations_are_rejected(session: Session, overrides: dict) -> None:
    tracker, item = setup(session)
    base = obs(item, 100000, 0)
    fields = {**base.__dict__, **overrides}
    with pytest.raises(InvalidObservationError):
        tracker.observe(item, PriceObservation(**fields))
