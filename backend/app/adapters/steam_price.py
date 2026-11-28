"""Steam store price endpoint (first-party, public, undocumented).

Verified by the project owner with a real response (appid 1850570, on sale in Indonesia):
  {"<appid>": {"success": true, "data": {"price_overview": {"currency": "IDR",
   "initial": 53999900, "final": 13499900, "discount_percent": 75,
   "initial_formatted": "Rp 539 999", "final_formatted": "Rp 134 999"}}}}
Amounts are in hundredths of the currency (final 13499900 is shown as Rp 134 999).

NOT verified (handled defensively, see tests): the shape for free games, for apps that are not
sold in the region, and batching several appids in one request. One request is made per app.
The cc (country) parameter is always sent: without it Steam guessed the country from the
caller's IP address.
"""

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import httpx

from app.adapters.errors import NormalizationError
from app.adapters.http import FetchError, Throttle, get_json
from app.core.time import utcnow

logger = logging.getLogger(__name__)

API_URL = "https://store.steampowered.com/api/appdetails"
SOURCE = "steam"
# Community reports suggest about 200 requests per 5 minutes (not verified): stay well below.
DEFAULT_MIN_INTERVAL_SECONDS = 1.5


@dataclass(frozen=True)
class SteamPriceQuote:
    app_id: str
    price_minor: int  # "final": what you pay now
    original_price_minor: int  # "initial": the price without discount
    discount_percent: int
    currency: str
    region: str
    observed_at: datetime


@dataclass
class SteamPriceFetch:
    quotes: list[SteamPriceQuote] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)  # success=false (not sold here, bad id)
    no_price: list[str] = field(default_factory=list)  # no price_overview (free or not for sale)
    errors: dict[str, str] = field(default_factory=dict)
    requests_total: int = 0
    requests_failed: int = 0


def _whole_number(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise NormalizationError(f"{name} is not an integer")
    return value


def parse_entry(
    app_id: str, payload: Any, country: str, observed_at: datetime
) -> SteamPriceQuote | Literal["unavailable", "no_price"]:
    if not isinstance(payload, dict):
        raise NormalizationError("response is not an object")
    entry = payload.get(app_id)
    if not isinstance(entry, dict):
        raise NormalizationError(f"no entry for app {app_id}")
    if entry.get("success") is not True:
        return "unavailable"
    data = entry.get("data")
    overview = data.get("price_overview") if isinstance(data, dict) else None
    if not isinstance(overview, dict):
        return "no_price"

    currency = overview.get("currency")
    if not isinstance(currency, str) or len(currency) != 3:
        raise NormalizationError("missing or invalid currency")
    initial = _whole_number(overview.get("initial"), "initial")
    final = _whole_number(overview.get("final"), "final")
    discount = _whole_number(overview.get("discount_percent"), "discount_percent")
    if initial < 0 or final < 0:
        raise NormalizationError("negative price")
    if final > initial:
        raise NormalizationError("final price is higher than initial price")
    if not 0 <= discount <= 100:
        raise NormalizationError("discount_percent out of range")
    return SteamPriceQuote(
        app_id=app_id,
        price_minor=final,
        original_price_minor=initial,
        discount_percent=discount,
        currency=currency.upper(),
        region=country.upper(),
        observed_at=observed_at,
    )


class SteamPriceAdapter:
    source = SOURCE

    def __init__(
        self,
        client: httpx.Client,
        country: str = "ID",
        throttle: Throttle | None = None,
        max_attempts: int = 3,
        backoff_base: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._client = client
        self._country = country.upper()
        self._throttle = throttle or Throttle(DEFAULT_MIN_INTERVAL_SECONDS)
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._sleep = sleep
        self._clock = clock

    def fetch_prices(self, app_ids: Sequence[str]) -> SteamPriceFetch:
        result = SteamPriceFetch()
        for app_id in app_ids:
            if not app_id.isdigit():
                result.errors[app_id] = "invalid app id (digits only)"
                continue
            result.requests_total += 1
            self._throttle.wait()
            try:
                payload = get_json(
                    self._client,
                    API_URL,
                    params={
                        "appids": app_id,
                        "cc": self._country.lower(),
                        "filters": "price_overview",
                    },
                    max_attempts=self._max_attempts,
                    backoff_base=self._backoff_base,
                    sleep=self._sleep,
                )
                parsed = parse_entry(app_id, payload, self._country, self._clock())
            except FetchError as exc:
                logger.warning("Steam price request for %s failed: %s", app_id, exc)
                result.requests_failed += 1
                result.errors[app_id] = str(exc)
                continue
            except NormalizationError as exc:
                logger.warning("Steam price for %s rejected: %s", app_id, exc)
                result.errors[app_id] = str(exc)
                continue
            if isinstance(parsed, SteamPriceQuote):
                result.quotes.append(parsed)
            elif parsed == "unavailable":
                result.unavailable.append(app_id)
            else:
                result.no_price.append(app_id)
        return result
