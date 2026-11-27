# Detection, countdowns, reminders and price tracking (Phase 4)

Nothing here sends a notification. It detects, records and schedules.

## Giveaway detection (`services/detection.py`)

Flow: adapter fetch -> normalize -> validate (runner) -> compare with the database -> classify ->
persist. A promotion's identity is `(game_id, dedupe_key)`, where the key is
`source|promotion_type|start_date`. Games are identified by `(platform, platform_game_id)`, never
by title, so capitalisation or renames never create duplicates.

| Change | Meaning |
|---|---|
| NEW | First time this promotion window is seen (already-expired newcomers are ignored) |
| UPDATED | A tracked field changed: status, type, is_free, end date, end-date exactness, prices |
| EXISTING | Seen again, nothing changed |
| EXPIRED | The end date passed, the source says expired, or (after a **successful** scan) the source stopped listing it |

Rules worth knowing:

- A passed end date always wins over a stale source status.
- **Absence expires a promotion only after a SUCCESS scan of that same source.** PARTIAL or FAILED
  scans prove nothing about what is no longer listed. Risk: a source that wrongly answers
  "nothing" with a successful empty response would expire everything; that is accepted for now.
- An end date moving later is "extended", earlier is "ended earlier" (both exposed on the change).
- Title/image changes update the game row but do not count as promotion updates.
- Expiring a promotion cancels its pending reminders.
- Each scan is logged in `platform_scan_logs`.

Limitation: if a source first reports no start date and later reports one, the dedupe key
changes and it counts as a new promotion. A game listed by two different sources is two games
until cross-source matching exists.

## Countdown (`services/countdown.py`)

Uses the source's real end date, stored in UTC, shown in the user's timezone (default
`Asia/Jakarta`). No end date -> "End date unknown". An approximate end date is labelled
"(approximate)".

## Reminders (`services/reminders.py`)

- Rows only; a dispatcher sends them later. One row per (user, promotion, offset); offsets come
  from `REMINDER_OFFSETS_MINUTES` (default 24h, 6h, 1h, 30min).
- **Only a known, EXACT end date creates reminders.** This is new in Phase 4 and exists because
  real data showed GamerPower end times can be ~8 hours later than the real deadline
  (`promotions.end_date_exact`, migration 0002). Epic is exact; GamerPower is not.
- Offsets already in the past when a promotion is discovered are not created (no burst of
  stale reminders). Offsets that would fall before the promotion starts are not created.
- If the end date changes, PENDING reminders are rescheduled, or skipped when the new time is in
  the past. SENT/SKIPPED/FAILED reminders are never revived or resent.
- A removed offset cancels its pending reminders; an expired or no-longer-exact promotion cancels
  all pending reminders.

## Price tracking (`services/price_tracker.py`)

Input is a `PriceObservation` from any source (a Steam price adapter is NOT written yet; it needs
a real response to verify, see below). Each `(game, currency, region)` has its own history;
prices are never compared across currencies or regions and nothing is converted.

Events: DISCOUNT_STARTED, PRICE_DROPPED (further drop), PRICE_INCREASED, DISCOUNT_ENDED,
RECORDED_LOW, TARGET_PRICE_REACHED, AT_EXTERNAL_LOW. The first observation has no baseline, so
it produces no discount or drop events (only a target-price event if already at/below target).

Labels:

- **Recorded Lowest**: lowest price this app has recorded for that game/currency/region. Needs a
  minimum number of earlier observations (default 2) and must be strictly lower (a tie is not a
  new low). The event text says it is not a verified all-time low.
- **External Historical Lowest**: only when an external provider is plugged in, and only when its
  currency (and region, if given) matches. No provider is integrated yet.
- There is deliberately **no "all-time low"** label.

Target prices are stored without a currency and are interpreted in the configured
`STEAM_CURRENCY`/`STEAM_REGION`; observations in another currency/region never trigger them.

Alert deduplication uses `price_alerts` with the key
`game:currency:region:event:price`, so the same event at the same price is not alerted twice
(including after flapping back to that price). `notification_enabled = false` records history
but raises no alerts.

## Not done yet

- Steam price adapter (needs a verified real response, e.g. `appdetails` with `cc=id`).
- Steam wishlist import and the scheduler that calls these services (Phase 5).
- Notifications (Phase 6).
