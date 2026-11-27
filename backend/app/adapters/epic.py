"""Epic Games Store free-games feed (first-party, public, undocumented).

Endpoint verified live by the project owner on 2026-11-20 (country=ID). Verified fields:
data.Catalog.searchStore.elements[] with title, id, productSlug, urlSlug, price.totalPrice,
promotions.promotionalOffers / promotions.upcomingPromotionalOffers (startDate, endDate,
discountSetting.discountPercentage).
"""

import logging
import re
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from app.adapters.errors import NormalizationError
from app.adapters.http import FetchError, get_json
from app.adapters.models import AdapterFetch, NormalizedPromotion, SupportStatus
from app.models.enums import Platform, PromotionStatus, PromotionType

logger = logging.getLogger(__name__)

API_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
SOURCE = "epic"
FREE_GAMES_PAGE = "https://store.epicgames.com/en-US/free-games"
PRODUCT_URL = "https://store.epicgames.com/en-US/p/{slug}"
_SAFE_SLUG = re.compile(r"^[a-z0-9][a-z0-9\-/]*$")
# cdn1 was seen in the real data; cdn2 is a guess at a sibling and is harmless if unused.
IMAGE_HOSTS = frozenset({"cdn1.epicgames.com", "cdn2.epicgames.com"})
_IMAGE_PREFERENCE = ("OfferImageWide", "OfferImageTall", "Thumbnail")


def _parse_moment(value: object, name: str) -> datetime:
    if not isinstance(value, str):
        raise NormalizationError(f"missing {name}")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise NormalizationError(f"unparseable {name} {value!r}") from exc
    if moment.utcoffset() is None:
        raise NormalizationError(f"{name} has no timezone")
    return moment.astimezone(UTC)


def _iter_offers(container: Any) -> Iterator[dict[str, Any]]:
    """Offers live in groups: promotionalOffers -> [ {promotionalOffers: [offer, ...]} ].
    A bare list of offers is accepted too, in case the nesting differs."""
    if not isinstance(container, list):
        return
    for entry in container:
        if not isinstance(entry, dict):
            continue
        nested = entry.get("promotionalOffers")
        if isinstance(nested, list):
            yield from (offer for offer in nested if isinstance(offer, dict))
        elif "startDate" in entry:
            yield entry


def _is_free_offer(offer: dict[str, Any]) -> bool:
    # In this feed a free giveaway has discountPercentage == 0. Other values are ordinary
    # sales (seen: 20, 35, 40, 55, 70) and are not giveaways.
    setting = offer.get("discountSetting")
    return isinstance(setting, dict) and setting.get("discountPercentage") == 0


def _safe_slug(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_SLUG.match(value) else None


def _store_url(element: dict[str, Any]) -> str:
    # Verified 2026-11-20: productSlug is often null, and the real page slug is in
    # offerMappings (pageType "productHome"). The /p/<slug> URL pattern itself is from memory.
    mappings = element.get("offerMappings")
    if isinstance(mappings, list):
        for mapping in mappings:
            if isinstance(mapping, dict) and mapping.get("pageType") == "productHome":
                slug = _safe_slug(mapping.get("pageSlug"))
                if slug:
                    return PRODUCT_URL.format(slug=slug)
    slug = _safe_slug(element.get("productSlug"))
    if slug:
        return PRODUCT_URL.format(slug=slug)
    return FREE_GAMES_PAGE


def _image_url(element: dict[str, Any]) -> str | None:
    images = element.get("keyImages")
    if not isinstance(images, list):
        return None
    by_type = {img.get("type"): img.get("url") for img in images if isinstance(img, dict)}
    for image_type in _IMAGE_PREFERENCE:
        url = by_type.get(image_type)
        if isinstance(url, str):
            parsed = urlparse(url)
            if parsed.scheme == "https" and parsed.hostname in IMAGE_HOSTS:
                return url
    return None


def normalize_element(element: Any, country: str) -> list[NormalizedPromotion]:
    """One catalog element -> zero or more free promotions (active and/or upcoming)."""
    if not isinstance(element, dict):
        raise NormalizationError("element is not an object")
    for key in ("id", "title"):
        if not isinstance(element.get(key), str) or not element[key].strip():
            raise NormalizationError(f"missing field {key!r}")
    promotions = element.get("promotions")
    if not isinstance(promotions, dict):
        return []  # no promotion at all: normal, not an error

    price_block = element.get("price")
    price = price_block.get("totalPrice") if isinstance(price_block, dict) else None
    price = price if isinstance(price, dict) else {}
    original = price.get("originalPrice")
    original = original if isinstance(original, int) else None
    currency = price.get("currencyCode")
    currency = currency if isinstance(currency, str) and len(currency) == 3 else None
    already_free = original in (None, 0)

    found: list[NormalizedPromotion] = []
    for key, status in (
        ("promotionalOffers", PromotionStatus.ACTIVE),
        ("upcomingPromotionalOffers", PromotionStatus.UPCOMING),
    ):
        for offer in _iter_offers(promotions.get(key)):
            if not _is_free_offer(offer):
                continue
            if status == PromotionStatus.ACTIVE and price.get("discountPrice") != 0:
                raise NormalizationError(
                    f"{element['id']}: active free offer but price is not zero"
                )
            found.append(
                NormalizedPromotion(
                    platform=Platform.EPIC,
                    platform_game_id=element["id"],
                    title=element["title"].strip(),
                    # A price that was already 0 is not a giveaway we can vouch for.
                    promotion_type=(
                        PromotionType.UNKNOWN if already_free else PromotionType.FREE_TO_KEEP
                    ),
                    status=status,
                    is_free=True,
                    source=SOURCE,
                    store_url=_store_url(element),
                    image_url=_image_url(element),
                    source_url=FREE_GAMES_PAGE,
                    start_date=_parse_moment(offer.get("startDate"), "startDate"),
                    end_date=_parse_moment(offer.get("endDate"), "endDate"),
                    end_date_exact=True,  # the store's own deadline
                    # Amounts are in the source's minor units (IDR reports decimals=2).
                    original_price_minor=original,
                    current_price_minor=0,
                    currency=currency,
                    region=country,
                    discount_percent=None if already_free else 100,
                )
            )
    return found


class EpicAdapter:
    source = SOURCE
    support_status = SupportStatus.PARTIAL  # first-party but undocumented; see DATA_SOURCES.md
    allowed_hosts = frozenset({"store.epicgames.com"})
    allowed_image_hosts = IMAGE_HOSTS

    def __init__(
        self,
        client: httpx.Client,
        country: str = "ID",
        locale: str = "en-US",
        max_attempts: int = 3,
        backoff_base: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._country = country.upper()
        self._locale = locale
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._sleep = sleep

    def fetch_free_games(self) -> AdapterFetch:
        result = AdapterFetch(requests_total=1)
        try:
            payload = get_json(
                self._client,
                API_URL,
                params={
                    "locale": self._locale,
                    "country": self._country,
                    "allowCountries": self._country,
                },
                max_attempts=self._max_attempts,
                backoff_base=self._backoff_base,
                sleep=self._sleep,
            )
            elements = self._extract_elements(payload)
        except FetchError as exc:
            logger.warning("Epic feed failed: %s", exc)
            result.requests_failed = 1
            result.errors.append(str(exc))
            return result
        for element in elements:
            try:
                result.items.extend(normalize_element(element, self._country))
            except NormalizationError as exc:
                logger.warning("Epic: dropped element (%s)", exc)
                result.dropped += 1
                result.errors.append(str(exc))
        return result

    @staticmethod
    def _extract_elements(payload: Any) -> list[Any]:
        node: Any = payload
        for key in ("data", "Catalog", "searchStore", "elements"):
            if not isinstance(node, dict) or key not in node:
                raise FetchError("unexpected response shape (Epic format may have changed)")
            node = node[key]
        if not isinstance(node, list):
            raise FetchError("unexpected response shape: elements is not a list")
        return node
