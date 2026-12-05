# Scheduler (Phase 5)

APScheduler 3.x (`BackgroundScheduler`, in-process, UTC) as approved in Phase 0. The jobs are plain
functions; `JobRunner` adds overlap protection, bounded retries and logging; APScheduler only
decides WHEN. Code: `backend/app/scheduler/`.

## Jobs

| Job | Default interval | Setting | What it does |
|---|---|---|---|
| `giveaway_scan` | 30 min (min 5) | `GIVEAWAY_SCAN_INTERVAL_MINUTES` | Runs Epic and GamerPower, detects new/updated/expired promotions |
| `expire_check` | 5 min | `EXPIRE_CHECK_INTERVAL_MINUTES` | Expires promotions whose end date has passed |
| `reminder_prepare` | 5 min | `REMINDER_PREPARE_INTERVAL_MINUTES` | Creates/reschedules reminder rows (sends nothing) |
| `price_scan` | 360 min (min 15) | `PRICE_SCAN_INTERVAL_MINUTES` | Steam prices for wishlist items with an app id; records history, detects events |
| `wishlist_sync` | 1440 min (min 60) | `WISHLIST_SYNC_INTERVAL_MINUTES` | **Disabled**: no wishlist source exists (endpoint unverified) |
| `notification_retry` | 5 min | `NOTIFICATION_RETRY_INTERVAL_MINUTES` | **Disabled** until Phase 6 |

A disabled job is not scheduled; `GET /api/status` shows it with the reason. Minimum intervals are
enforced by the settings so a typo cannot hammer a source.

## Guarantees

- **No overlap:** APScheduler `max_instances=1` plus a non-blocking lock per job. A run that would
  overlap is skipped and counted (`skipped_overlaps`), not queued.
- **Missed runs:** `coalesce=True`, `misfire_grace_time=None`: after a laptop sleep a backlog
  becomes one late run rather than being silently dropped or fired many times.
- **Isolation:** each source is scanned and saved independently; a crash or database error for one
  source does not stop the others. A job exception never kills the scheduler thread.
- **Bounded retries:** a job that raises is retried up to `JOB_MAX_ATTEMPTS` (default 2) with
  `JOB_RETRY_BACKOFF_SECONDS * 2^n` waits. A job that returns FAILED is not retried (adapters
  already retry their own HTTP requests). Run statuses: SUCCESS, PARTIAL, FAILED, SKIPPED.
- **Few requests:** one request per Steam app (throttled 1.5 s), 1 Epic + 3 GamerPower requests
  per giveaway scan.
- **Short transactions:** network first, database transaction after. A slow request never holds a
  database lock. SQLite runs in WAL mode with a 30 s busy timeout.

## Restart behaviour

- Promotions, reminders, price history, alert dedupe keys and scan logs are in the database, so
  nothing is lost and nothing is duplicated after a restart (unique constraints + status
  transitions).
- On startup each scan job waits until one interval after its last SUCCESSFUL scan (the oldest
  one across sources), but never less than `SCHEDULER_STARTUP_DELAY_SECONDS`. A source that never
  succeeded is scanned right after the delay. This also stops `uvicorn --reload` from re-scanning
  on every code change.
- In-memory job counters (`runs`, `failures`, last result) reset on restart. Last scan times and
  counts in `/api/status` come from the database.

## Logging

Every run logs its start time, finish time, duration and result counts (games found, new,
updated, existing, expired, dropped, failures). Per-source scan lines and failures are logged too.

## Status

`GET /health`: liveness, database, and `scheduler`: `running`, `stopped` or `disabled`.
`GET /api/status`: scheduler jobs (state, next run, last run, counts, errors, runs/failures,
skipped overlaps), per-source last scan/last success, open promotions, pending and due reminders.
No authentication yet (Phase 7); it exposes no secrets.

## Running

Apply migrations first (`alembic upgrade head`). Without tables the jobs fail, log it and keep
running. Set `SCHEDULER_ENABLED=false` to run the API without background scanning. With the
scheduler on, the app contacts Epic, GamerPower and Steam shortly after startup.

## Limitations

- One process only: running two app instances would run every job twice.
- Notification sending and the wishlist import are not implemented; their jobs are disabled.
- Job counters are not persisted.
