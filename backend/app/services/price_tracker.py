"""Steam wishlist price tracking (no notifications; it only detects and records).

Labels are deliberate:
- RECORDED_LOWEST: the lowest price THIS app has observed, for one game in one currency and
  region. It says nothing about the game's real history before we started watching.
- EXTERNAL_HISTORICAL_LOWEST: from an external provider, only when one is integrated and its
  currency matches.
- There is intentionally NO "all-time low" label: with incomplete data we cannot claim it.

Prices are never compared across currencies or regions; each (game, currency, region) has its
own independent history.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from sqlalchemy.orm import Session

from app.adapters.steam_price import SteamPriceQuote
from app.models import PriceHistory, WishlistItem
from app.models.enums import AlertType
from app.repositories.notifications import PriceAlertRepository
from app.repositories.price_history import PriceHistoryRepository

logger = logging.getLogger(__name__)


class PriceEventKind(StrEnum):
    DISCOUNT_STARTED = "DISCOUNT_STARTED"
    DISCOUNT_ENDED = "DISCOUNT_ENDED"
    PRICE_DROPPED = "PRICE_DROPPED"
    PRICE_INCREASED = "PRICE_INCREASED"
    RECORDED_LOW = "RECORDED_LOW"
    TARGET_PRICE_REACHED = "TARGET_PRICE_REACHED"
    AT_EXTERNAL_LOW = "AT_EXTERNAL_LOW"


class PriceLabel(StrEnum):
    RECORDED_LOWEST = "Recorded Lowest"
    EXTERNAL_HISTORICAL_LOWEST = "External Historical Lowest"


# Events worth alerting about. Increases and sale endings are informational only.
ALERT_TYPES: dict[PriceEventKind, AlertType] = {
    PriceEventKind.DISCOUNT_STARTED: AlertType.DISCOUNT_STARTED,
    PriceEventKind.PRICE_DROPPED: AlertType.PRICE_DROPPED,
    PriceEventKind.RECORDED_LOW: AlertType.RECORDED_LOW,
    PriceEventKind.TARGET_PRICE_REACHED: AlertType.TARGET_PRICE,
    PriceEventKind.AT_EXTERNAL_LOW: AlertType.EXTERNAL_LOW,
}


class InvalidObservationError(ValueError):
    pass


@dataclass(frozen=True)
class PriceObservation:
    game_id: int
    price_minor: int
    currency: str
    region: str
    source: str
    observed_at: datetime
    original_price_minor: int | None = None
    discount_percent: int | None = None

    def problems(self) -> list[str]:
        found: list[str] = []
        if self.price_minor < 0:
            found.append("negative price")
        if self.original_price_minor is not None and self.original_price_minor < 0:
            found.append("negative original price")
        if len(self.currency) != 3:
            found.append("currency must be a 3-letter code")
        if len(self.region) != 2:
            found.append("region must be a 2-letter code")
        if self.observed_at.utcoffset() is None:
            found.append("observed_at must be timezone-aware")
        if self.discount_percent is not None and not 0 <= self.discount_percent <= 100:
            found.append("discount_percent out of range")
        return found

    @property
    def is_discounted(self) -> bool:
        if self.original_price_minor is not None:
            return self.price_minor < self.original_price_minor
        return bool(self.discount_percent)


def observation_from_quote(quote: SteamPriceQuote, game_id: int) -> PriceObservation:
    """Turn an adapter quote into a tracker observation for a known game row."""
    return PriceObservation(
        game_id=game_id,
        price_minor=quote.price_minor,
        currency=quote.currency,
        region=quote.region,
        source="steam",
        observed_at=quote.observed_at,
        original_price_minor=quote.original_price_minor,
        discount_percent=quote.discount_percent,
    )


@dataclass(frozen=True)
class ExternalLow:
    price_minor: int
    currency: str
    region: str | None  # None = the provider does not say
    source: str
    as_of: datetime


class ExternalLowProvider(Protocol):
    def lowest(self, game_id: int, currency: str, region: str) -> ExternalLow | None: ...


@dataclass(frozen=True)
class PriceEvent:
    kind: PriceEventKind
    price_minor: int
    previous_price_minor: int | None
    currency: str
    region: str
    label: PriceLabel | None = None
    detail: str = ""


@dataclass
class PriceCheck:
    recorded: bool
    events: list[PriceEvent] = field(default_factory=list)
    alerts: list[PriceEvent] = field(default_factory=list)  # events that are new AND alertable
    notes: list[str] = field(default_factory=list)
    previous_price_minor: int | None = None
    observation_count: int = 0  # observations in this currency/region BEFORE this one


def _is_discounted_row(row: PriceHistory) -> bool:
    if row.original_price_minor is not None:
        return row.price_minor < row.original_price_minor
    return bool(row.discount_percent)


class SteamPriceTrackerService:
    def __init__(
        self,
        session: Session,
        currency: str,
        region: str,
        external: ExternalLowProvider | None = None,
        min_observations_for_recorded_low: int = 2,
    ) -> None:
        # currency/region are the user's configured ones: target prices are stored in them.
        self.currency = currency.upper()
        self.region = region.upper()
        self.external = external
        self.min_observations = min_observations_for_recorded_low
        self.history = PriceHistoryRepository(session)
        self.alerts = PriceAlertRepository(session)

    def observe(self, item: WishlistItem, obs: PriceObservation) -> PriceCheck:
        problems = obs.problems()
        if problems:
            raise InvalidObservationError("; ".join(problems))
        if obs.game_id != item.game_id:
            raise InvalidObservationError("observation is for a different game")
        currency, region = obs.currency.upper(), obs.region.upper()

        if self.history.exists(obs.game_id, currency, region, obs.source, obs.observed_at):
            return PriceCheck(recorded=False, notes=["duplicate observation ignored"])

        latest = self.history.latest(obs.game_id, currency, region)
        previous = self.history.latest_before(obs.game_id, currency, region, obs.observed_at)
        count_before = self.history.count(obs.game_id, currency, region)
        low_before = self.history.recorded_low(obs.game_id, currency, region)
        first_seen = self.history.first_observed_at(obs.game_id, currency, region)

        self.history.add(
            obs.game_id,
            obs.price_minor,
            currency,
            region,
            obs.source,
            obs.observed_at,
            original_price_minor=obs.original_price_minor,
            discount_percent=obs.discount_percent,
        )
        check = PriceCheck(
            recorded=True,
            previous_price_minor=previous.price_minor if previous else None,
            observation_count=count_before,
        )

        if latest is not None and latest.observed_at > obs.observed_at:
            check.notes.append("older than the latest observation: recorded, no events")
            return check

        self._price_changes(check, obs, previous, currency, region)
        self._recorded_low(check, obs, low_before, count_before, first_seen, currency, region)
        self._target(check, item, obs, previous, currency, region)
        self._external(check, obs, previous, currency, region)
        self._record_alerts(check, item, obs)
        return check

    # -- detection rules -------------------------------------------------------------

    def _price_changes(
        self,
        check: PriceCheck,
        obs: PriceObservation,
        previous: PriceHistory | None,
        currency: str,
        region: str,
    ) -> None:
        if previous is None:
            # No baseline, so nothing can be called a new discount or a drop.
            check.notes.append("first observation for this currency/region")
            return
        was_discounted = _is_discounted_row(previous)
        if obs.is_discounted and not was_discounted:
            kind = PriceEventKind.DISCOUNT_STARTED
        elif obs.price_minor < previous.price_minor:
            kind = PriceEventKind.PRICE_DROPPED
        elif obs.price_minor > previous.price_minor:
            kind = (
                PriceEventKind.DISCOUNT_ENDED
                if was_discounted and not obs.is_discounted
                else PriceEventKind.PRICE_INCREASED
            )
        else:
            return
        check.events.append(
            PriceEvent(kind, obs.price_minor, previous.price_minor, currency, region)
        )

    def _recorded_low(
        self,
        check: PriceCheck,
        obs: PriceObservation,
        low_before: PriceHistory | None,
        count_before: int,
        first_seen: datetime | None,
        currency: str,
        region: str,
    ) -> None:
        if low_before is None or count_before < self.min_observations:
            return
        if obs.price_minor < low_before.price_minor:  # a tie is not a new low
            since = first_seen.date().isoformat() if first_seen else "unknown"
            check.events.append(
                PriceEvent(
                    PriceEventKind.RECORDED_LOW,
                    obs.price_minor,
                    low_before.price_minor,
                    currency,
                    region,
                    label=PriceLabel.RECORDED_LOWEST,
                    detail=(
                        f"lowest price this app has recorded ({count_before} earlier "
                        f"observations since {since}); not a verified all-time low"
                    ),
                )
            )

    def _target(
        self,
        check: PriceCheck,
        item: WishlistItem,
        obs: PriceObservation,
        previous: PriceHistory | None,
        currency: str,
        region: str,
    ) -> None:
        target = item.target_price_minor
        if target is None:
            return
        if (currency, region) != (self.currency, self.region):
            check.notes.append(
                f"target price not evaluated: observation is {currency}/{region} but targets "
                f"are in {self.currency}/{self.region}"
            )
            return
        crossed = previous is None or previous.price_minor > target
        if obs.price_minor <= target and crossed:
            check.events.append(
                PriceEvent(
                    PriceEventKind.TARGET_PRICE_REACHED,
                    obs.price_minor,
                    previous.price_minor if previous else None,
                    currency,
                    region,
                    detail=f"target {target}",
                )
            )

    def _external(
        self,
        check: PriceCheck,
        obs: PriceObservation,
        previous: PriceHistory | None,
        currency: str,
        region: str,
    ) -> None:
        if self.external is None:
            check.notes.append("no external historical data source integrated")
            return
        low = self.external.lowest(obs.game_id, currency, region)
        if low is None:
            check.notes.append("external source has no data for this game")
            return
        if low.currency.upper() != currency or (low.region and low.region.upper() != region):
            check.notes.append(
                "external low skipped: different currency/region "
                f"({low.currency}/{low.region} vs {currency}/{region}); no conversion is done"
            )
            return
        crossed = previous is None or previous.price_minor > low.price_minor
        if obs.price_minor <= low.price_minor and crossed:
            check.events.append(
                PriceEvent(
                    PriceEventKind.AT_EXTERNAL_LOW,
                    obs.price_minor,
                    previous.price_minor if previous else None,
                    currency,
                    region,
                    label=PriceLabel.EXTERNAL_HISTORICAL_LOWEST,
                    detail=f"{low.source}, as of {low.as_of.date().isoformat()}",
                )
            )

    def _record_alerts(self, check: PriceCheck, item: WishlistItem, obs: PriceObservation) -> None:
        if not item.notification_enabled:
            return
        for event in check.events:
            alert_type = ALERT_TYPES.get(event.kind)
            if alert_type is None:
                continue
            key = (
                f"{obs.game_id}:{event.currency}:{event.region}:"
                f"{event.kind.value}:{event.price_minor}"
            )
            _, fresh = self.alerts.record_if_new(item.id, alert_type, key)
            if fresh:
                check.alerts.append(event)
