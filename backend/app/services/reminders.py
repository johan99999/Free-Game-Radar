import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models import Promotion
from app.models.enums import PromotionStatus, ReminderStatus
from app.repositories.promotions import OPEN_STATUSES, PromotionRepository
from app.repositories.reminders import ReminderRepository

logger = logging.getLogger(__name__)


def reminder_times(end_date: datetime, offsets: Iterable[int]) -> list[tuple[int, datetime]]:
    """(offset_minutes, moment) pairs, longest offset first."""
    return [(o, end_date - timedelta(minutes=o)) for o in sorted(set(offsets), reverse=True)]


def reminders_allowed(promo: Promotion) -> bool:
    """Only a known, EXACT end date on a still-open promotion can drive reminders. An approximate
    end date can be hours off, so a '1 hour left' reminder could arrive after it ended."""
    return (
        promo.end_date is not None
        and promo.end_date_exact
        and promo.status in (PromotionStatus.ACTIVE, PromotionStatus.UPCOMING)
    )


@dataclass
class ReminderSyncReport:
    created: int = 0
    rescheduled: int = 0
    skipped: int = 0  # pending reminders cancelled
    unchanged: int = 0
    not_created_past: int = 0  # offsets already in the past when discovered
    promotions_without_reminders: int = 0  # unknown/approximate end date or closed

    def add(self, other: "ReminderSyncReport") -> None:
        self.created += other.created
        self.rescheduled += other.rescheduled
        self.skipped += other.skipped
        self.unchanged += other.unchanged
        self.not_created_past += other.not_created_past
        self.promotions_without_reminders += other.promotions_without_reminders


class ReminderService:
    """Creates and maintains reminder ROWS. It sends nothing; a dispatcher (Phase 5/6) reads
    the due rows later."""

    def __init__(self, session: Session, offsets: Sequence[int]) -> None:
        self.offsets = tuple(sorted(set(offsets), reverse=True))
        self.reminders = ReminderRepository(session)
        self.promotions = PromotionRepository(session)

    def sync_promotion(
        self, user_id: int, promo: Promotion, now: datetime
    ) -> ReminderSyncReport:
        report = ReminderSyncReport()
        rows = self.reminders.list_for_promotion(user_id, promo.id)
        existing = {r.offset_minutes: r for r in rows}

        if not reminders_allowed(promo) or promo.end_date is None:
            for reminder in existing.values():
                if reminder.status == ReminderStatus.PENDING:
                    self.reminders.set_skipped(reminder)
                    report.skipped += 1
            report.promotions_without_reminders += 1
            return report

        wanted = dict(reminder_times(promo.end_date, self.offsets))
        for offset, when in wanted.items():
            current = existing.get(offset)
            # A reminder before the promotion even starts makes no sense.
            usable = when > now and (promo.start_date is None or when >= promo.start_date)
            if current is None:
                if usable:
                    self.reminders.add_if_missing(user_id, promo.id, offset, when)
                    report.created += 1
                else:
                    report.not_created_past += 1
            elif current.status != ReminderStatus.PENDING:
                report.unchanged += 1  # already sent/skipped/failed: never revived or resent
            elif current.scheduled_for == when:
                report.unchanged += 1
            elif usable:
                self.reminders.reschedule(current, when)
                report.rescheduled += 1
            else:
                self.reminders.set_skipped(current)
                report.skipped += 1

        # An offset that was removed from the configuration should not fire any more.
        for offset, reminder in existing.items():
            if offset not in wanted and reminder.status == ReminderStatus.PENDING:
                self.reminders.set_skipped(reminder)
                report.skipped += 1
        return report

    def sync_all(self, user_id: int, now: datetime) -> ReminderSyncReport:
        total = ReminderSyncReport()
        for promo in self.promotions.list_open():
            if promo.status in OPEN_STATUSES:
                total.add(self.sync_promotion(user_id, promo, now))
        return total
