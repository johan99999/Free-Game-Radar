import logging
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.orm import Session

from app.models.enums import Platform
from app.repositories.games import GameRepository
from app.repositories.wishlist import WishlistRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WishlistEntry:
    app_id: str
    title: str


class WishlistSource(Protocol):
    """Where a user's Steam wishlist comes from. No real source exists yet: the Steam wishlist
    endpoint has not been verified against a real response (see docs)."""

    def fetch(self, steam_id: str) -> list[WishlistEntry]: ...


@dataclass
class WishlistSyncReport:
    added: int = 0
    already_present: int = 0
    invalid: int = 0


def sync_wishlist(
    session: Session, user_id: int, entries: list[WishlistEntry]
) -> WishlistSyncReport:
    """Add missing wishlist entries. Nothing is ever removed: items the user added by hand must
    not disappear just because a remote list is missing them."""
    report = WishlistSyncReport()
    games = GameRepository(session)
    wishlist = WishlistRepository(session)
    for entry in entries:
        if not entry.app_id.isdigit() or not entry.title.strip():
            report.invalid += 1
            continue
        game, _ = games.upsert(Platform.STEAM, entry.app_id, entry.title.strip())
        _, created = wishlist.add(user_id, game.id, steam_app_id=entry.app_id)
        if created:
            report.added += 1
        else:
            report.already_present += 1
    return report
