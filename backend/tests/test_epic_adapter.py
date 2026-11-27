import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.adapters import gamerpower
from app.adapters.epic import FREE_GAMES_PAGE, EpicAdapter, normalize_element
from app.adapters.errors import NormalizationError
from app.adapters.registry import build_adapters
from app.adapters.runner import run_scan
from app.models.enums import Platform, PromotionStatus, PromotionType, ScanStatus

FIXTURES = Path(__file__).parent / "fixtures"
EPIC_FIXTURE = "epic_trimmed_2026-11-20.json"


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_adapter(handler) -> EpicAdapter:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return EpicAdapter(client, country="ID", sleep=lambda _: None)


def serve(payload: object) -> EpicAdapter:
    return make_adapter(lambda request: httpx.Response(200, json=payload))


def by_title(items, title):
    return [p for p in items if p.title == title]


def test_request_uses_expected_params() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=load(EPIC_FIXTURE))

    make_adapter(handler).fetch_free_games()
    assert seen == [{"locale": "en-US", "country": "ID", "allowCountries": "ID"}]


def test_active_free_game() -> None:
    items = serve(load(EPIC_FIXTURE)).fetch_free_games().items
    [mark] = by_title(items, "Mark of the Deep")
    assert mark.platform == Platform.EPIC
    assert mark.platform_game_id == "1f9a12b06b4f437790b6913ad136a08c"
    assert mark.status == PromotionStatus.ACTIVE
    assert mark.promotion_type == PromotionType.FREE_TO_KEEP
    assert mark.is_free is True
    assert mark.start_date == datetime(2026, 11, 19, 16, 0, tzinfo=UTC)
    assert mark.end_date == datetime(2026, 11, 26, 16, 0, tzinfo=UTC)
    assert mark.end_date_exact is True
    assert (mark.original_price_minor, mark.current_price_minor) == (16599900, 0)
    assert (mark.currency, mark.region, mark.discount_percent) == ("IDR", "ID", 100)
    # productSlug is null for this game; the real slug comes from offerMappings.
    assert mark.store_url == "https://store.epicgames.com/en-US/p/mark-of-the-deep-f7dc08"
    assert mark.image_url == (
        "https://cdn1.epicgames.com/spt-assets/83a240506a884c10ad8fb99694e57a0d/"
        "mark-of-the-deep-w1ygr.png"
    )
    assert mark.source == "epic"


def test_upcoming_free_game_ignores_its_sale_window() -> None:
    items = serve(load(EPIC_FIXTURE)).fetch_free_games().items
    [bread] = by_title(items, "Bread and Fred")  # also has a 40% sale window listed first
    assert bread.status == PromotionStatus.UPCOMING
    assert bread.start_date == datetime(2026, 11, 26, 16, 0, tzinfo=UTC)
    assert bread.end_date == datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
    assert bread.original_price_minor == 10399900


def test_game_that_was_already_free_is_not_called_free_to_keep() -> None:
    items = serve(load(EPIC_FIXTURE)).fetch_free_games().items
    [firestone] = by_title(items, "Firestone \u2013 Idle Clicker Online RPG")  # en dash survives
    assert firestone.promotion_type == PromotionType.UNKNOWN
    assert firestone.discount_percent is None
    assert firestone.status == PromotionStatus.UPCOMING


def test_ordinary_sales_are_not_giveaways() -> None:
    items = serve(load(EPIC_FIXTURE)).fetch_free_games().items
    titles = {p.title for p in items}
    assert titles.isdisjoint({"Ghostrunner 2", "LISA: The Definitive Edition", "Monument Valley"})
    assert "TerraScape" not in titles
    assert len(items) == 3


def test_full_scan_passes_validation() -> None:
    result = run_scan(serve(load(EPIC_FIXTURE)))
    assert result.status == ScanStatus.SUCCESS
    assert len(result.items) == 3
    assert result.dropped == 0


def test_product_slug_builds_a_product_url() -> None:
    element = load(EPIC_FIXTURE)["data"]["Catalog"]["searchStore"]["elements"][2]  # Ghostrunner 2
    element["promotions"]["promotionalOffers"] = [
        {
            "promotionalOffers": [
                {
                    "startDate": "2026-11-19T16:00:00.000Z",
                    "endDate": "2026-11-26T16:00:00.000Z",
                    "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0},
                }
            ]
        }
    ]
    element["price"]["totalPrice"]["discountPrice"] = 0
    [promo] = normalize_element(element, "ID")
    assert promo.store_url == "https://store.epicgames.com/en-US/p/ghostrunner-2"


def test_real_verbatim_record_normalizes_on_its_own() -> None:
    record = load("epic_mark_of_the_deep_2026-11-20.json")
    [promo] = normalize_element(record, "ID")
    assert promo.title == "Mark of the Deep"
    assert promo.status == PromotionStatus.ACTIVE
    assert promo.end_date == datetime(2026, 11, 26, 16, 0, tzinfo=UTC)


def test_images_from_unexpected_hosts_are_ignored_not_fatal() -> None:
    record = load("epic_mark_of_the_deep_2026-11-20.json")
    for image in record["keyImages"]:
        image["url"] = "https://evil.example/x.png"
    [promo] = normalize_element(record, "ID")
    assert promo.image_url is None


def test_image_falls_back_through_preferred_types() -> None:
    record = load("epic_mark_of_the_deep_2026-11-20.json")
    record["keyImages"] = [i for i in record["keyImages"] if i["type"] == "Thumbnail"]
    [promo] = normalize_element(record, "ID")
    assert promo.image_url is not None
    assert promo.image_url.endswith("mark-of-the-deep-1lope.png")


def test_mapping_slug_wins_over_product_slug_and_unsafe_ones_are_ignored() -> None:
    record = load("epic_mark_of_the_deep_2026-11-20.json")
    record["productSlug"] = "other-slug"
    [promo] = normalize_element(record, "ID")
    assert promo.store_url.endswith("/p/mark-of-the-deep-f7dc08")
    record["offerMappings"][0]["pageSlug"] = "../evil?x"
    [promo] = normalize_element(record, "ID")
    assert promo.store_url.endswith("/p/other-slug")


def test_unsafe_slug_falls_back_to_free_games_page() -> None:
    element = load(EPIC_FIXTURE)["data"]["Catalog"]["searchStore"]["elements"][0]
    element["productSlug"] = "../../evil?x=1"
    [promo] = normalize_element(element, "ID")
    assert promo.store_url == FREE_GAMES_PAGE


def test_odd_price_shapes_do_not_crash() -> None:
    element = {"id": "a", "title": "T", "price": "free?", "promotions": {}}
    assert normalize_element(element, "ID") == []


def test_element_without_promotions_is_ignored_not_an_error() -> None:
    assert normalize_element({"id": "a", "title": "T"}, "ID") == []
    assert normalize_element({"id": "a", "title": "T", "promotions": None}, "ID") == []


@pytest.mark.parametrize("bad", ["text", {"title": "x"}, {"id": "x"}, {"id": "", "title": "x"}])
def test_malformed_elements_raise(bad: object) -> None:
    with pytest.raises(NormalizationError):
        normalize_element(bad, "ID")


def test_offer_without_dates_drops_the_element_but_not_the_scan() -> None:
    payload = load(EPIC_FIXTURE)
    elements = payload["data"]["Catalog"]["searchStore"]["elements"]
    del elements[4]["promotions"]["promotionalOffers"][0]["promotionalOffers"][0]["endDate"]
    result = run_scan(serve(payload))
    assert result.status == ScanStatus.PARTIAL
    assert result.dropped == 1
    assert {p.title for p in result.items} == {
        "Firestone \u2013 Idle Clicker Online RPG",
        "Bread and Fred",
    }


def test_active_free_offer_with_a_nonzero_price_is_dropped() -> None:
    payload = load(EPIC_FIXTURE)
    payload["data"]["Catalog"]["searchStore"]["elements"][4]["price"]["totalPrice"][
        "discountPrice"
    ] = 5000
    result = run_scan(serve(payload))
    assert result.dropped == 1
    assert by_title(result.items, "Mark of the Deep") == []


def test_no_elements_is_a_successful_empty_scan() -> None:
    payload = {"data": {"Catalog": {"searchStore": {"elements": []}}}}
    result = run_scan(serve(payload))
    assert result.status == ScanStatus.SUCCESS
    assert result.items == []


@pytest.mark.parametrize("payload", [{"data": None}, {"errors": ["x"]}, [], "oops"])
def test_unexpected_shape_is_a_failed_scan(payload: object) -> None:
    result = run_scan(serve(payload))
    assert result.status == ScanStatus.FAILED
    assert "unexpected response shape" in (result.error_text or "")


def test_http_failure_is_a_failed_scan() -> None:
    adapter = make_adapter(lambda request: httpx.Response(500))
    assert run_scan(adapter).status == ScanStatus.FAILED


def test_gamerpower_end_time_is_end_of_day_not_the_stores_deadline() -> None:
    """Real data, 2026-11-20: Mark of the Deep ends 16:00 UTC at Epic, but GamerPower says
    23:59:00. GamerPower end times are approximate and must not drive precise countdowns."""
    epic_end = by_title(serve(load(EPIC_FIXTURE)).fetch_free_games().items, "Mark of the Deep")[
        0
    ].end_date
    gp_raw = load("gamerpower_epic_2026-11-20.json")[0]
    gp_end = gamerpower.normalize_item(gp_raw, Platform.EPIC).end_date
    assert epic_end is not None
    assert gp_end is not None
    assert gp_end > epic_end
    assert (gp_end - epic_end).total_seconds() > 7 * 3600


def test_build_adapters_returns_independent_sources() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    adapters = build_adapters(client)
    assert [a.source for a in adapters] == ["epic", "gamerpower"]
