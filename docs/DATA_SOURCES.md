# Data sources and adapter status (Phase 3)

Last verified: **2026-11-20**, from real responses the project owner downloaded and shared.
Nothing below is marked SUPPORTED: that needs a first-party source tested against real responses.

## Summary

| Platform | Source | Status | Verified against real data? |
|---|---|---|---|
| Epic | Epic `freeGamesPromotions` (first-party, undocumented) | PARTIAL | Endpoint and key fields confirmed live on 2026-11-20 via the owner's summary; tests use a **reconstructed** fixture, not the raw file |
| Steam | GamerPower | PARTIAL | Yes: 1 real giveaway parsed |
| GOG | GamerPower | PARTIAL | Yes: a real giveaway was parsed on 2026-12-05 (verbatim fixture) |
| Ubisoft | GamerPower | PARTIAL | Endpoint answered, but no giveaway existed to parse |
| EA app | GamerPower (`origin`) | UNSUPPORTED | Platform name not confirmed |
| Rockstar | none found | UNSUPPORTED | n/a |

## Epic adapter

- **Data source:** `GET https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions`
  with `locale=en-US&country=ID&allowCountries=ID`. First-party and public, but undocumented
  (it can change without notice). No key.
- **Supported promotion types:** free giveaways, both running now and upcoming (next week's
  window is announced in advance). Ordinary sales are ignored.
- **Fields available (verified 2026-11-20):** offer id (stable, used as the game ID), title,
  `productSlug`/`urlSlug`, regional price in IDR (`price.totalPrice`, 2 decimals), exact start and
  end times in UTC.
- **What the real data taught us:**
  - A giveaway is an offer with `discountPercentage == 0`. Other values (20, 35, 40, 55, 70
    seen) are ordinary sales listed in the same structure, often in the same game's list.
  - Upcoming giveaways appear under `upcomingPromotionalOffers`; this week's started
    `2026-11-19T16:00Z` and ends `2026-11-26T16:00Z`; the next ones start `2026-11-26T16:00Z`.
  - One element (Firestone) already had price 0 before its promotion, so its promotion is not a
    price drop. It is recorded as `UNKNOWN`, not free-to-keep.
- **Verified from a full real record (Mark of the Deep, 2026-11-20):**
  - Offer nesting is `promotions.promotionalOffers -> [ {promotionalOffers: [offer]} ]`.
  - `productSlug` is `null` for some games and `urlSlug` can be a hash. The usable page slug is in
    `offerMappings[]` (`pageType: "productHome"`), here `mark-of-the-deep-f7dc08`.
  - Images are in `keyImages` (types `OfferImageWide`, `OfferImageTall`, `Thumbnail`) on
    `cdn1.epicgames.com`. The adapter prefers Wide, then Tall, then Thumbnail, and ignores images
    on other hosts instead of dropping the promotion.
  - `categories` contains `freegames` for giveaway items (not used yet; a possible extra check).
- **Missing or unverified:**
  - The URL pattern `https://store.epicgames.com/en-US/p/<slug>` is from memory: open the link
    for a real giveaway to confirm. Elements without `offerMappings` or a usable `productSlug`
    fall back to the generic free-games page.
  - Only one element was seen in full. The other six in the fixture are reconstructed.
- **Limitations:** unofficial endpoint; prices are in the source's minor units (decimals=2 for
  IDR) and are not yet normalised against Steam's units (Phase 4); `epic.json` raw fixture
  should replace the reconstructed one.
- **Cross-check with GamerPower (real data):** Mark of the Deep ends `2026-11-26T16:00Z` at Epic
  (23:00 WIB) but GamerPower says `2026-11-26 23:59:00`. GamerPower's times are end-of-day
  approximations, about 8 hours late here. **Prefer Epic's own times.**
- **Last successful scan:** recorded per run in `platform_scan_logs` (wired up in Phase 5).

## GamerPower adapter

- **Data source:** `GET https://www.gamerpower.com/api/giveaways?platform=<p>&type=game`. No API
  key. A third party, not the stores. **Attribution to GamerPower is required** (their terms);
  add it to the UI/README before publishing.
- **Platforms queried by default:** `steam`, `gog`, `ubisoft`. Epic is skipped on purpose (it gets
  its own first-party adapter). `origin` (EA) is available but off until confirmed.
- **Supported promotion types:** free-to-keep only, derived from "Giveaway" in the title. Free
  weekends are detected by wording; anything else is `UNKNOWN`. This is a heuristic.
- **Fields available:** id, title, worth (USD market value), image, description, instructions,
  GamerPower URLs, published date, end date, status, platforms.
- **Fields missing:** the real store URL (links go through GamerPower's redirect page), the
  store's own game ID (so the same game cannot yet be matched across sources), a start date
  (`published_date` is when GamerPower listed it, not when the promotion began), and the
  timezone of `end_date`.
- **Verified behaviour (2026-11-20):**
  - Returns a JSON list when giveaways exist.
  - Returns an **object** `{"status":0,"status_message":"No active giveaways..."}` when there are
    none. The adapter treats this as a successful, empty scan.
  - `end_date` is `"N/A"` for some giveaways (the Steam one) and `"YYYY-MM-DD HH:MM:SS"` otherwise.
  - Unknown platform name `ea-origin` returns HTTP 404.
- **Limitations and risks:**
  - `end_date` has no stated timezone (assumed UTC). Compared with Epic's real deadline for the
    same game it is about 8 hours late (see the Epic section), so it is an end-of-day
    approximation. **Do not use it for precise countdowns.** Phase 4 should prefer first-party
    times (Epic) whenever both are known.
  - Each GamerPower giveaway becomes its own `games` row (`gamerpower-<id>`). Cross-source
    de-duplication is Phase 4 work.
  - Some "giveaways" need extra steps (the Steam sample needs an Alienware account and 10 ARP
    points). The data does not say so in a structured field.
  - Rate limits are not documented in what I verified. The adapter waits 1s between requests,
    retries only timeouts/429/5xx with exponential backoff, and honours `Retry-After` (capped 60s).
- **Last successful scan:** recorded per run in `platform_scan_logs` (wired up in Phase 5).

## Steam price adapter (`adapters/steam_price.py`)

- **Source:** `GET https://store.steampowered.com/api/appdetails?appids=<id>&cc=id&filters=price_overview`.
  First-party, public, undocumented. No key. One request per app, throttled to 1.5 s apart.
- **Verified with a real response (appid 1850570, on sale in Indonesia):** keyed by app id;
  `success`, `data.price_overview` with `currency` (IDR), `initial` (price before discount),
  `final` (current price), `discount_percent` (75), and formatted strings.
- **Units:** amounts are hundredths of the currency (`final` 13499900 = "Rp 134 999"). This matches
  Epic's IDR amounts, and a test checks it against the response's own formatted strings. (The
  Phase 0 plan said Steam IDR had no decimals; that was wrong.)
- **Verified:** an explicit `cc=id` returns the same IDR prices. An earlier request that
  accidentally omitted `cc` also answered in IDR, so Steam had guessed the country from the
  caller's IP; the adapter therefore always sends `cc`.
- **Verified:** a free-to-play game (Dota 2, appid 570) returns `{"570":{"success":true,
  "data":[]}}`: `data` is an empty list, reported as `no_price`.
- **Unverified, handled defensively:** apps not sold in the region (`success: false` ->
  `unavailable`),
  batching several app ids per request (not used), the rate limit (about 200 per 5 minutes is
  community folklore), and what Steam returns for currencies with different minor units.
- **Not covered:** this gives the current price only. Steam has no price history; history comes
  from our own observations (and optionally an external provider later).

## Reliability design (all adapters)

- Timeout on every request (`HTTP_TIMEOUT_SECONDS`), bounded retries, throttle between calls.
- Normalise, then validate (https only, allow-listed hosts, timezone-aware dates, sane prices).
- Invalid items are dropped and counted; they never reach the database.
- `run_scan` never raises: a crash becomes a FAILED result, and other adapters still run.
- A scan is SUCCESS, PARTIAL (some errors/drops), or FAILED (every request failed).

## Still to verify

1. Epic: URL pattern check by opening a real link; a raw `epic.json` fixture for the other elements.
2. Whether GamerPower lists GOG/Ubisoft/EA items, and what they look like.
3. GamerPower `end_date` timezone (compare against store deadlines once Epic data is in).
4. Steam price endpoint: an unavailable/region-locked app, batching several app ids, the rate limit, and currencies with other minor units.
