"""The scheduled jobs, as plain functions over a JobContext. They hold no timers of their own:
the runner adds logging/retries/overlap protection and APScheduler only decides WHEN.

Rule used by every job that talks to the network: fetch first, then open a database
transaction to write. A slow request must never keep a database transaction open."""

import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from app.adapters.base import PlatformAdapter
from app.adapters.runner import run_scan
from app.adapters.steam_price import SteamPriceAdapter
from app.core.config import Settings
from app.core.time import utcnow
from app.db.session import session_scope
from app.models import WishlistItem
from app.models.enums import ScanStatus
from app.repositories.reminders import ReminderRepository
from app.repositories.users import UserRepository
from app.repositories.wishlist import WishlistRepository
from app.scheduler.status import JobOutcome, RunStatus
from app.services.detection import ChangeKind, GameDetectionService
from app.services.price_tracker import (
    InvalidObservationError,
    SteamPriceTrackerService,
    observation_from_quote,
)
from app.services.reminders import ReminderService
from app.services.wishlist_sync import WishlistSource, sync_wishlist

logger = logging.getLogger(__name__)


@dataclass
class JobContext:
    settings: Settings
    session_factory: sessionmaker[Session]
    adapters: Sequence[PlatformAdapter]
    price_adapter: SteamPriceAdapter | None = None
    wishlist_source: WishlistSource | None = None
    notification_worker: Callable[[], JobOutcome] | None = None  # Phase 6
    clock: Callable[[], datetime] = utcnow


def giveaway_scan(ctx: JobContext) -> JobOutcome:
    """Run every adapter independently; one source failing never stops the others."""
    totals: Counter[str] = Counter()
    failed = 0
    partial = 0
    for adapter in ctx.adapters:
        result = run_scan(adapter, clock=ctx.clock)  # network, no database transaction open
        try:
            with session_scope(ctx.session_factory) as session:
                report = GameDetectionService(session).process_scan(result, ctx.clock())
        except Exception:  # a database problem for one source must not stop the rest
            logger.exception("Scan %s: saving results failed", adapter.source)
            failed += 1
            totals["save_failures"] += 1
            continue
        new = len(report.of_kind(ChangeKind.NEW))
        updated = len(report.of_kind(ChangeKind.UPDATED))
        existing = len(report.of_kind(ChangeKind.EXISTING))
        expired = len(report.of_kind(ChangeKind.EXPIRED))
        logger.info(
            "Scan %s: status=%s found=%d new=%d updated=%d existing=%d expired=%d dropped=%d%s",
            adapter.source,
            result.status.value,
            len(result.items),
            new,
            updated,
            existing,
            expired,
            result.dropped,
            f" errors: {result.error_text}" if result.errors else "",
        )
        totals["games_found"] += len(result.items)
        totals["new"] += new
        totals["updated"] += updated
        totals["existing"] += existing
        totals["expired"] += expired
        totals["dropped"] += result.dropped
        if result.status == ScanStatus.FAILED:
            failed += 1
        elif result.status == ScanStatus.PARTIAL:
            partial += 1

    total_sources = len(ctx.adapters)
    totals["sources"] = total_sources
    totals["sources_failed"] = failed
    if total_sources and failed == total_sources:
        status = RunStatus.FAILED
    elif failed or partial:
        status = RunStatus.PARTIAL
    else:
        status = RunStatus.SUCCESS
    return JobOutcome(status, dict(totals))


def expire_check(ctx: JobContext) -> JobOutcome:
    with session_scope(ctx.session_factory) as session:
        changes = GameDetectionService(session).expire_due_promotions(ctx.clock())
    for change in changes:
        logger.info(
            "Expired promotion %s (%s): %s", change.promotion_id, change.title, change.reason
        )
    return JobOutcome(RunStatus.SUCCESS, {"expired": len(changes)})


def reminder_prepare(ctx: JobContext) -> JobOutcome:
    """Create/reschedule reminder ROWS. Sending is a later phase; the rows survive restarts."""
    now = ctx.clock()
    with session_scope(ctx.session_factory) as session:
        user = UserRepository(session).get_or_create_default(ctx.settings.default_timezone)
        service = ReminderService(session, ctx.settings.reminder_offsets_minutes)
        report = service.sync_all(user.id, now)
        due = ReminderRepository(session).count_due(now)
    return JobOutcome(
        RunStatus.SUCCESS,
        {
            "created": report.created,
            "rescheduled": report.rescheduled,
            "skipped": report.skipped,
            "unchanged": report.unchanged,
            "not_created_past": report.not_created_past,
            "no_reminders": report.promotions_without_reminders,
            "due_now": due,
        },
    )


def wishlist_sync(ctx: JobContext) -> JobOutcome:
    source = ctx.wishlist_source
    if source is None:
        return JobOutcome(RunStatus.SKIPPED, message="no wishlist source configured")
    with session_scope(ctx.session_factory) as session:
        user = UserRepository(session).get_or_create_default(ctx.settings.default_timezone)
        user_id, steam_id = user.id, user.steam_id
    if not steam_id:
        return JobOutcome(RunStatus.SKIPPED, message="the user has no Steam ID")
    entries = source.fetch(steam_id)  # network first, outside any transaction
    with session_scope(ctx.session_factory) as session:
        report = sync_wishlist(session, user_id, entries)
    return JobOutcome(
        RunStatus.SUCCESS,
        {
            "added": report.added,
            "already_present": report.already_present,
            "invalid": report.invalid,
        },
    )


def price_scan(ctx: JobContext) -> JobOutcome:
    adapter = ctx.price_adapter
    if adapter is None:
        return JobOutcome(RunStatus.SKIPPED, message="no price adapter configured")

    # 1) read what to fetch, then close the transaction
    with session_scope(ctx.session_factory) as session:
        user = UserRepository(session).get_or_create_default(ctx.settings.default_timezone)
        items = WishlistRepository(session).list_tracked(user.id)
        item_ids_by_app: dict[str, list[int]] = {}
        for item in items:
            if item.steam_app_id:
                item_ids_by_app.setdefault(item.steam_app_id, []).append(item.id)
    if not item_ids_by_app:
        return JobOutcome(RunStatus.SUCCESS, {"apps": 0}, "no wishlist items with a Steam app id")

    # 2) network, no transaction open (one request per app, throttled by the adapter)
    fetched = adapter.fetch_prices(sorted(item_ids_by_app))

    # 3) write
    events = alerts = invalid = 0
    with session_scope(ctx.session_factory) as session:
        tracker = SteamPriceTrackerService(
            session, ctx.settings.steam_currency, ctx.settings.steam_region
        )
        for quote in fetched.quotes:
            for item_id in item_ids_by_app.get(quote.app_id, []):
                tracked = session.get(WishlistItem, item_id)
                if tracked is None:
                    continue  # removed while we were fetching
                try:
                    check = tracker.observe(tracked, observation_from_quote(quote, tracked.game_id))
                except InvalidObservationError as exc:
                    logger.warning("Price for app %s rejected: %s", quote.app_id, exc)
                    invalid += 1
                    continue
                events += len(check.events)
                alerts += len(check.alerts)

    counts = {
        "apps": len(item_ids_by_app),
        "quotes": len(fetched.quotes),
        "no_price": len(fetched.no_price),
        "unavailable": len(fetched.unavailable),
        "errors": len(fetched.errors) + invalid,
        "events": events,
        "alerts": alerts,
    }
    logger.info("Price scan: %s", " ".join(f"{k}={v}" for k, v in counts.items()))
    if fetched.requests_total and fetched.requests_failed == fetched.requests_total:
        return JobOutcome(RunStatus.FAILED, counts, "every price request failed")
    if counts["errors"]:
        return JobOutcome(RunStatus.PARTIAL, counts)
    return JobOutcome(RunStatus.SUCCESS, counts)
