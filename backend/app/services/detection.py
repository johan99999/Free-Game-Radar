import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy.orm import Session

from app.adapters.models import NormalizedPromotion, ScanResult
from app.core.time import utcnow
from app.models import Promotion
from app.models.enums import Platform, PromotionStatus, PromotionType, ScanStatus
from app.repositories.games import GameRepository
from app.repositories.promotions import (
    OPEN_STATUSES,
    PromotionData,
    PromotionRepository,
    make_dedupe_key,
)
from app.repositories.reminders import ReminderRepository
from app.repositories.scan_logs import ScanLogRepository

logger = logging.getLogger(__name__)

# Fields whose change means the promotion itself changed. Title and image changes only update
# the game row (e.g. capitalisation fixes) and never count as a promotion update.
TRACKED_FIELDS = (
    "status",
    "promotion_type",
    "is_free",
    "end_date",
    "end_date_exact",
    "original_price_minor",
    "current_price_minor",
    "currency",
    "region",
    "discount_percent",
)


class ChangeKind(StrEnum):
    NEW = "NEW"
    UPDATED = "UPDATED"
    EXISTING = "EXISTING"
    EXPIRED = "EXPIRED"


@dataclass
class PromotionChange:
    kind: ChangeKind
    promotion_id: int
    game_id: int
    platform: Platform
    title: str
    source: str
    promotion_type: PromotionType
    status: PromotionStatus
    changed_fields: tuple[str, ...] = ()
    previous_end_date: datetime | None = None
    end_date: datetime | None = None
    reason: str | None = None

    @property
    def end_extended(self) -> bool:
        return (
            "end_date" in self.changed_fields
            and self.previous_end_date is not None
            and self.end_date is not None
            and self.end_date > self.previous_end_date
        )

    @property
    def ended_earlier(self) -> bool:
        return (
            "end_date" in self.changed_fields
            and self.previous_end_date is not None
            and self.end_date is not None
            and self.end_date < self.previous_end_date
        )


@dataclass
class DetectionReport:
    source: str
    changes: list[PromotionChange] = field(default_factory=list)
    ignored_expired: int = 0

    def of_kind(self, kind: ChangeKind) -> list[PromotionChange]:
        return [c for c in self.changes if c.kind == kind]


def to_promotion_data(item: NormalizedPromotion, status: PromotionStatus) -> PromotionData:
    return PromotionData(
        promotion_type=item.promotion_type,
        source=item.source,
        is_free=item.is_free,
        status=status,
        start_date=item.start_date,
        end_date=item.end_date,
        end_date_exact=item.end_date_exact,
        original_price_minor=item.original_price_minor,
        current_price_minor=item.current_price_minor,
        currency=item.currency,
        region=item.region,
        discount_percent=item.discount_percent,
        source_url=item.source_url,
    )


def _snapshot(promo: Promotion) -> dict[str, object]:
    return {name: getattr(promo, name) for name in TRACKED_FIELDS}


class GameDetectionService:
    """Fetch -> normalize -> validate (done by adapters and the runner) -> compare with the
    database -> determine change -> persist. Sends no notifications."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.games = GameRepository(session)
        self.promotions = PromotionRepository(session)
        self.reminders = ReminderRepository(session)
        self.scan_logs = ScanLogRepository(session)

    def process_scan(self, result: ScanResult, now: datetime | None = None) -> DetectionReport:
        now = now or utcnow()
        report = DetectionReport(source=result.source)
        log = self.scan_logs.start(result.source, result.started_at)

        seen: set[int] = set()
        for item in result.items:
            change = self._process_item(item, now, report)
            if change is not None:
                report.changes.append(change)
                seen.add(change.promotion_id)

        # Absence only means "ended early" after a COMPLETE, successful scan. A partial or
        # failed scan proves nothing about what the source no longer lists.
        if result.status == ScanStatus.SUCCESS:
            for promo in self.promotions.list_open_for_source(result.source, seen):
                ended_early = promo.end_date is None or promo.end_date > now
                reason = "no longer listed by the source"
                if ended_early:
                    reason += " (ended earlier than expected or end date unknown)"
                report.changes.append(self._expire(promo, reason))

        # Anything whose end date has passed is expired, whatever the source says.
        already = {c.promotion_id for c in report.changes if c.kind == ChangeKind.EXPIRED}
        report.changes.extend(self.expire_due_promotions(now, already))

        self.scan_logs.finish(
            log,
            result.status,
            result.finished_at,
            items_found=len(result.items),
            error=result.error_text,
        )
        return report

    def expire_due_promotions(
        self, now: datetime, already: set[int] | None = None
    ) -> list[PromotionChange]:
        """Expire every open promotion whose end date has passed (also used by the scheduler)."""
        skip = already or set()
        return [
            self._expire(promo, "end date passed")
            for promo in self.promotions.list_due_for_expiry(now)
            if promo.id not in skip
        ]

    def _process_item(
        self, item: NormalizedPromotion, now: datetime, report: DetectionReport
    ) -> PromotionChange | None:
        # The source's status can be stale; a passed end date always wins.
        status = item.status
        if item.end_date is not None and item.end_date <= now:
            status = PromotionStatus.EXPIRED

        known = self.games.get_by_platform_id(item.platform, item.platform_game_id)
        if known is None and status == PromotionStatus.EXPIRED:
            report.ignored_expired += 1  # never seen while running; do not even create the game
            return None
        game, _ = self.games.upsert(
            item.platform, item.platform_game_id, item.title, item.store_url, item.image_url
        )
        key = make_dedupe_key(item.source, item.promotion_type, item.start_date)
        existing = self.promotions.find(game.id, key)

        if existing is None:
            if status == PromotionStatus.EXPIRED:
                report.ignored_expired += 1  # never seen while running; nothing to track
                return None
            promo, _ = self.promotions.upsert(game.id, to_promotion_data(item, status), now)
            return self._change(ChangeKind.NEW, promo, game.title)

        before = _snapshot(existing)
        previous_end = existing.end_date
        promo, _ = self.promotions.upsert(game.id, to_promotion_data(item, status), now)
        after = _snapshot(promo)
        changed = tuple(name for name in TRACKED_FIELDS if before[name] != after[name])
        if not changed:
            return self._change(ChangeKind.EXISTING, promo, game.title)

        was_open = before["status"] in OPEN_STATUSES
        if was_open and promo.status == PromotionStatus.EXPIRED:
            self.reminders.skip_pending_for_promotion(promo.id)
            return self._change(
                ChangeKind.EXPIRED, promo, game.title, changed, previous_end, "source or end date"
            )
        return self._change(ChangeKind.UPDATED, promo, game.title, changed, previous_end)

    def _expire(self, promo: Promotion, reason: str) -> PromotionChange:
        previous_end = promo.end_date
        self.promotions.mark_expired(promo)
        self.reminders.skip_pending_for_promotion(promo.id)
        game = self.games.get(promo.game_id)
        title = game.title if game else ""
        platform = game.platform if game else Platform.OTHER
        return PromotionChange(
            kind=ChangeKind.EXPIRED,
            promotion_id=promo.id,
            game_id=promo.game_id,
            platform=platform,
            title=title,
            source=promo.source,
            promotion_type=promo.promotion_type,
            status=promo.status,
            changed_fields=("status",),
            previous_end_date=previous_end,
            end_date=promo.end_date,
            reason=reason,
        )

    def _change(
        self,
        kind: ChangeKind,
        promo: Promotion,
        title: str,
        changed: tuple[str, ...] = (),
        previous_end: datetime | None = None,
        reason: str | None = None,
    ) -> PromotionChange:
        game = self.games.get(promo.game_id)
        return PromotionChange(
            kind=kind,
            promotion_id=promo.id,
            game_id=promo.game_id,
            platform=game.platform if game else Platform.OTHER,
            title=title,
            source=promo.source,
            promotion_type=promo.promotion_type,
            status=promo.status,
            changed_fields=changed,
            previous_end_date=previous_end,
            end_date=promo.end_date,
            reason=reason,
        )
