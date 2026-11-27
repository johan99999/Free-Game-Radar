from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import GiveawayReminder, Promotion
from app.models.enums import Platform, PromotionStatus, PromotionType, ReminderStatus
from app.repositories.games import GameRepository
from app.repositories.promotions import PromotionData, PromotionRepository
from app.repositories.reminders import ReminderRepository
from app.repositories.users import UserRepository
from app.services.reminders import ReminderService, reminder_times, reminders_allowed

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
OFFSETS = (1440, 360, 60, 30)


def make_promo(
    session: Session,
    end: datetime | None,
    exact: bool = True,
    start: datetime | None = None,
    status: PromotionStatus = PromotionStatus.ACTIVE,
    game_id: str = "g1",
) -> Promotion:
    game, _ = GameRepository(session).upsert(Platform.EPIC, game_id, f"Game {game_id}")
    promo, _ = PromotionRepository(session).upsert(
        game.id,
        PromotionData(
            promotion_type=PromotionType.FREE_TO_KEEP,
            source="epic",
            is_free=True,
            status=status,
            start_date=start,
            end_date=end,
            end_date_exact=exact,
        ),
        now=NOW,
    )
    return promo


def set_end(session: Session, promo: Promotion, end: datetime) -> None:
    PromotionRepository(session).upsert(
        promo.game_id,
        PromotionData(
            promotion_type=promo.promotion_type,
            source=promo.source,
            is_free=True,
            status=promo.status,
            start_date=promo.start_date,
            end_date=end,
            end_date_exact=True,
        ),
        now=NOW,
    )


def all_reminders(session: Session) -> list[GiveawayReminder]:
    return list(session.scalars(select(GiveawayReminder).order_by(GiveawayReminder.offset_minutes)))


def setup(session: Session):
    return UserRepository(session).get_or_create_default(), ReminderService(session, OFFSETS)


def test_reminder_times_are_end_minus_offset() -> None:
    end = datetime(2026, 11, 26, 16, 0, tzinfo=UTC)
    times = dict(reminder_times(end, OFFSETS))
    assert times[1440] == datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    assert times[30] == datetime(2026, 11, 26, 15, 30, tzinfo=UTC)
    assert [o for o, _ in reminder_times(end, OFFSETS)] == [1440, 360, 60, 30]


def test_creates_one_reminder_per_offset(session: Session) -> None:
    user, service = setup(session)
    end = NOW + 3 * DAY
    promo = make_promo(session, end)
    report = service.sync_promotion(user.id, promo, NOW)
    assert report.created == 4
    rows = all_reminders(session)
    assert {r.offset_minutes: r.scheduled_for for r in rows} == {
        o: end - timedelta(minutes=o) for o in OFFSETS
    }
    assert all(r.status == ReminderStatus.PENDING for r in rows)


def test_syncing_twice_never_duplicates(session: Session) -> None:
    user, service = setup(session)
    promo = make_promo(session, NOW + 3 * DAY)
    service.sync_promotion(user.id, promo, NOW)
    report = service.sync_promotion(user.id, promo, NOW)
    assert (report.created, report.unchanged) == (0, 4)
    assert len(all_reminders(session)) == 4


def test_offsets_already_in_the_past_are_not_created(session: Session) -> None:
    user, service = setup(session)
    promo = make_promo(session, NOW + timedelta(hours=5))
    report = service.sync_promotion(user.id, promo, NOW)
    assert (report.created, report.not_created_past) == (2, 2)
    assert [r.offset_minutes for r in all_reminders(session)] == [30, 60]


def test_unknown_end_date_gets_no_reminders(session: Session) -> None:
    user, service = setup(session)
    promo = make_promo(session, None)
    report = service.sync_promotion(user.id, promo, NOW)
    assert report.promotions_without_reminders == 1
    assert all_reminders(session) == []


def test_approximate_end_date_gets_no_reminders(session: Session) -> None:
    user, service = setup(session)
    promo = make_promo(session, NOW + 3 * DAY, exact=False)
    assert reminders_allowed(promo) is False
    service.sync_promotion(user.id, promo, NOW)
    assert all_reminders(session) == []


def test_extended_end_date_reschedules_pending_reminders(session: Session) -> None:
    user, service = setup(session)
    promo = make_promo(session, NOW + 3 * DAY)
    service.sync_promotion(user.id, promo, NOW)
    new_end = NOW + 5 * DAY
    set_end(session, promo, new_end)
    report = service.sync_promotion(user.id, promo, NOW)
    assert (report.rescheduled, report.created) == (4, 0)
    assert {r.offset_minutes: r.scheduled_for for r in all_reminders(session)} == {
        o: new_end - timedelta(minutes=o) for o in OFFSETS
    }
    assert len(all_reminders(session)) == 4


def test_earlier_end_date_skips_reminders_that_would_be_in_the_past(session: Session) -> None:
    user, service = setup(session)
    promo = make_promo(session, NOW + 3 * DAY)
    service.sync_promotion(user.id, promo, NOW)
    set_end(session, promo, NOW + timedelta(hours=4))
    report = service.sync_promotion(user.id, promo, NOW)
    assert (report.skipped, report.rescheduled) == (2, 2)
    status = {r.offset_minutes: r.status for r in all_reminders(session)}
    assert status[1440] == ReminderStatus.SKIPPED
    assert status[360] == ReminderStatus.SKIPPED
    assert status[60] == ReminderStatus.PENDING
    assert status[30] == ReminderStatus.PENDING


def test_sent_reminders_are_never_touched_or_resent(session: Session) -> None:
    user, service = setup(session)
    end = NOW + 3 * DAY
    promo = make_promo(session, end)
    service.sync_promotion(user.id, promo, NOW)
    sent = next(r for r in all_reminders(session) if r.offset_minutes == 1440)
    assert ReminderRepository(session).mark_sent(sent.id, NOW) is True
    set_end(session, promo, NOW + 5 * DAY)
    report = service.sync_promotion(user.id, promo, NOW)
    assert report.rescheduled == 3
    assert sent.status == ReminderStatus.SENT
    assert sent.scheduled_for == end - timedelta(minutes=1440)


def test_expired_promotion_cancels_pending_reminders(session: Session) -> None:
    user, service = setup(session)
    promo = make_promo(session, NOW + 3 * DAY)
    service.sync_promotion(user.id, promo, NOW)
    promo.status = PromotionStatus.EXPIRED
    report = service.sync_promotion(user.id, promo, NOW)
    assert report.skipped == 4
    assert all(r.status == ReminderStatus.SKIPPED for r in all_reminders(session))


def test_no_reminder_is_scheduled_before_the_promotion_starts(session: Session) -> None:
    user, service = setup(session)
    start = NOW + 2 * DAY + timedelta(hours=12)
    promo = make_promo(session, NOW + 3 * DAY, start=start, status=PromotionStatus.UPCOMING)
    report = service.sync_promotion(user.id, promo, NOW)
    assert report.created == 3  # the 24h reminder would fall before the start
    assert 1440 not in {r.offset_minutes for r in all_reminders(session)}


def test_removing_an_offset_from_the_configuration_cancels_it(session: Session) -> None:
    user, service = setup(session)
    promo = make_promo(session, NOW + 3 * DAY)
    service.sync_promotion(user.id, promo, NOW)
    smaller = ReminderService(session, (360, 60))
    report = smaller.sync_promotion(user.id, promo, NOW)
    assert report.skipped == 2
    status = {r.offset_minutes: r.status for r in all_reminders(session)}
    assert status[1440] == ReminderStatus.SKIPPED
    assert status[30] == ReminderStatus.SKIPPED
    assert status[360] == ReminderStatus.PENDING


def test_sync_all_covers_every_open_promotion(session: Session) -> None:
    user, service = setup(session)
    make_promo(session, NOW + 3 * DAY, game_id="a")
    make_promo(session, NOW + 4 * DAY, game_id="b")
    make_promo(session, NOW + 4 * DAY, game_id="c", status=PromotionStatus.EXPIRED)
    report = service.sync_all(user.id, NOW)
    assert report.created == 8
    assert len(all_reminders(session)) == 8


def test_due_reminders_become_available_at_the_right_time(session: Session) -> None:
    user, service = setup(session)
    end = NOW + 3 * DAY
    promo = make_promo(session, end)
    service.sync_promotion(user.id, promo, NOW)
    repo = ReminderRepository(session)
    assert repo.due(NOW) == []
    just_after_first = end - timedelta(minutes=1440) + timedelta(minutes=1)
    [due] = repo.due(just_after_first)
    assert due.offset_minutes == 1440
