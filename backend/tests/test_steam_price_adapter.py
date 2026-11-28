import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from app.adapters.errors import NormalizationError
from app.adapters.http import Throttle
from app.adapters.steam_price import SteamPriceAdapter, parse_entry
from app.models.enums import Platform
from app.repositories.games import GameRepository
from app.repositories.users import UserRepository
from app.repositories.wishlist import WishlistRepository
from app.services.price_tracker import (
    PriceEventKind,
    SteamPriceTrackerService,
    observation_from_quote,
)

FIXTURE = Path(__file__).parent / "fixtures" / "steam_price_1850570_idr_sale.json"
NOW = datetime(2026, 11, 22, 8, 0, tzinfo=UTC)


def real() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def make_adapter(handler) -> SteamPriceAdapter:
    return SteamPriceAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)),
        country="ID",
        throttle=Throttle(0),
        sleep=lambda _: None,
        clock=lambda: NOW,
    )


def serve(payload: object) -> SteamPriceAdapter:
    return make_adapter(lambda request: httpx.Response(200, json=payload))


# ---- the real response ----


def test_parses_the_real_sale_response() -> None:
    fetched = serve(real()).fetch_prices(["1850570"])
    [quote] = fetched.quotes
    assert quote.app_id == "1850570"
    assert (quote.price_minor, quote.original_price_minor) == (13499900, 53999900)
    assert quote.discount_percent == 75
    assert (quote.currency, quote.region) == ("IDR", "ID")
    assert quote.observed_at == NOW
    assert fetched.errors == {}


def test_amounts_are_in_hundredths_of_the_currency() -> None:
    """Evidence for the unit assumption: the response's own formatted strings."""
    overview = real()["1850570"]["data"]["price_overview"]

    def whole_rupiah(text: str) -> int:
        return int(re.sub(r"\D", "", text))

    assert whole_rupiah(overview["final_formatted"]) * 100 == overview["final"]
    assert whole_rupiah(overview["initial_formatted"]) * 100 == overview["initial"]


def test_the_country_is_always_sent_explicitly() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=real())

    make_adapter(handler).fetch_prices(["1850570"])
    assert seen == [{"appids": "1850570", "cc": "id", "filters": "price_overview"}]


def test_real_free_to_play_response_means_no_price() -> None:
    """Verified with a real response (Dota 2, cc=id): success is true but data is an empty LIST."""
    payload = json.loads(
        (FIXTURE.parent / "steam_price_570_free_to_play.json").read_text(encoding="utf-8")
    )
    fetched = serve(payload).fetch_prices(["570"])
    assert fetched.no_price == ["570"]
    assert fetched.quotes == []
    assert fetched.errors == {}


# ---- shapes that were NOT verified against real data (defensive handling) ----


def test_unavailable_app_is_not_an_error() -> None:
    fetched = serve({"999": {"success": False}}).fetch_prices(["999"])
    assert fetched.unavailable == ["999"]
    assert fetched.quotes == []
    assert fetched.errors == {}


@pytest.mark.parametrize("data", [{}, {"name": "Free Game"}])  # synthetic variants
def test_app_without_a_price_overview_has_no_price(data: object) -> None:
    fetched = serve({"570": {"success": True, "data": data}}).fetch_prices(["570"])
    assert fetched.no_price == ["570"]
    assert fetched.errors == {}


@pytest.mark.parametrize(
    "overview",
    [
        {"currency": "IDR", "initial": 100, "final": 200, "discount_percent": 0},  # final > initial
        {"currency": "IDR", "initial": 100, "final": 50, "discount_percent": 150},
        {"currency": "IDR", "initial": -1, "final": -1, "discount_percent": 0},
        {"currency": "ID", "initial": 100, "final": 50, "discount_percent": 50},
        {"currency": "IDR", "initial": "100", "final": 50, "discount_percent": 50},
        {"currency": "IDR", "initial": 100, "final": 50},
    ],
)
def test_malformed_prices_are_rejected(overview: dict) -> None:
    payload = {"1": {"success": True, "data": {"price_overview": overview}}}
    fetched = serve(payload).fetch_prices(["1"])
    assert fetched.quotes == []
    assert "1" in fetched.errors


@pytest.mark.parametrize("payload", ["oops", [], {"other": {"success": True}}])
def test_unexpected_shapes_are_errors(payload: object) -> None:
    fetched = serve(payload).fetch_prices(["1"])
    assert "1" in fetched.errors
    assert fetched.quotes == []


def test_parse_entry_rejects_non_objects() -> None:
    with pytest.raises(NormalizationError):
        parse_entry("1", "oops", "ID", NOW)


# ---- robustness ----


def test_invalid_app_ids_are_not_requested() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=real())

    fetched = make_adapter(handler).fetch_prices(["abc", "1850570&evil=1", "1850570"])
    assert len(calls) == 1
    assert set(fetched.errors) == {"abc", "1850570&evil=1"}
    assert len(fetched.quotes) == 1


def test_one_failing_app_does_not_lose_the_others() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["appids"] == "111":
            return httpx.Response(500)
        return httpx.Response(200, json=real())

    fetched = make_adapter(handler).fetch_prices(["111", "1850570"])
    assert [q.app_id for q in fetched.quotes] == ["1850570"]
    assert "111" in fetched.errors
    assert (fetched.requests_total, fetched.requests_failed) == (2, 1)


def test_requests_are_throttled() -> None:
    now = [0.0]
    sleeps: list[float] = []
    throttle = Throttle(1.5, clock=lambda: now[0], sleep=sleeps.append)
    adapter = SteamPriceAdapter(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=real()))),
        throttle=throttle,
        sleep=lambda _: None,
        clock=lambda: NOW,
    )
    adapter.fetch_prices(["1850570", "1850570"])
    assert sleeps == [pytest.approx(1.5)]


# ---- feeding the price tracker ----


def test_a_real_quote_flows_into_the_tracker(session: Session) -> None:
    user = UserRepository(session).get_or_create_default()
    game, _ = GameRepository(session).upsert(Platform.STEAM, "1850570", "Some Game")
    item, _ = WishlistRepository(session).add(user.id, game.id, "1850570")
    tracker = SteamPriceTrackerService(session, "IDR", "ID")

    # Earlier, the game was at full price (an observation from before the sale).
    earlier = serve(
        {
            "1850570": {
                "success": True,
                "data": {
                    "price_overview": {
                        "currency": "IDR",
                        "initial": 53999900,
                        "final": 53999900,
                        "discount_percent": 0,
                    }
                },
            }
        }
    )
    full_price = earlier.fetch_prices(["1850570"]).quotes[0]
    tracker.observe(item, observation_from_quote(full_price, game.id))

    sale = make_adapter(lambda request: httpx.Response(200, json=real()))
    sale._clock = lambda: NOW + timedelta(days=1)
    quote = sale.fetch_prices(["1850570"]).quotes[0]
    check = tracker.observe(item, observation_from_quote(quote, game.id))
    assert [e.kind for e in check.events] == [PriceEventKind.DISCOUNT_STARTED]
    assert check.previous_price_minor == 53999900
