# ShortLink — URL Shortener

A scalable URL shortener built with **FastAPI + PostgreSQL 16 + Redis 7**, featuring a server-rendered **Jinja2 + HTMX + Tailwind** web UI, Argon2/JWT authentication, link management, async click analytics, rate limiting, and hardened Docker deployment.

## Features

- Random 7-character Base62 short codes (`secrets`) and custom aliases (`[A-Za-z0-9_-]{3,32}`) with DB uniqueness enforcement and collision retry.
- Fast `302` redirects backed by Redis (`url:{code}`, 60s `miss:{code}` negative cache, single-round-trip Lua hot path combining rate limit + cache lookup + conditional click `XADD`) with graceful Postgres fallback.
- Authentication with Argon2id password hashing, HS256 JWT in `HttpOnly`, `SameSite=Lax` cookie (`Secure` in production), and `Authorization: Bearer` API support.
- Per-user link management (`GET/POST /api/v1/urls`, `GET/PATCH/DELETE /api/v1/urls/{code}`), soft deletes (codes permanently reserved), and immediate Redis invalidation on mutations.
- Off-path click analytics via Redis Stream (`clicks`) and background worker (`analytics_workers` consumer group with `XAUTOCLAIM` crash recovery, commit-then-`XACK` at-least-once delivery, salted HMAC-SHA256 `ip_hash`).
- Abuse protection: Redis fixed-window rate limits, domain blocklist, async DNS validation against private/loopback/link-local ranges, self-URL blocking, optional Google Safe Browsing API check, security headers, strict API/UI CSP, and HMAC-signed session-bound CSRF protection.
- Web UI (`/`, `/register`, `/login`, `/dashboard`, `/dashboard/links/{code}`) with pinned HTMX + SRI, inline SVG charts, and `404`/`410`/`429`/`503` error pages (`503` + `Retry-After: 2` when PostgreSQL is unavailable).

## Quick start (fresh clone)

### 1. Configure environment

```bash
cp .env.example .env
```

Generate strong random values for `SECRET_KEY`, `IP_HASH_SALT`, and `POSTGRES_PASSWORD` (and keep `DATABASE_URL` in sync with `POSTGRES_PASSWORD`):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"  # SECRET_KEY
python3 -c "import secrets; print(secrets.token_urlsafe(32))"  # IP_HASH_SALT
python3 -c "import secrets; print(secrets.token_urlsafe(24))"  # POSTGRES_PASSWORD
```

### 2. Start services and run migrations

```bash
docker compose up -d --build
docker compose exec app alembic upgrade head
```

Verify health:

```bash
curl http://localhost:8000/health
# {"status":"ok","db":"ok","redis":"ok"}
```

- Web UI: `http://localhost:8000/`
- OpenAPI docs: `http://localhost:8000/docs`

## Environment variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `ENV` | `development` | Sets cookie `Secure` flag when `production` |
| `BASE_URL` | `http://localhost:8000` | Base URL for generated `short_url` and self-link blocking |
| `SECRET_KEY` | *(required)* | Signs JWT session cookies and HMAC CSRF tokens |
| `IP_HASH_SALT` | *(required)* | Salt for HMAC-SHA256 visitor IP hashing (never stores raw IPs) |
| `POSTGRES_USER` | `shortlink` | PostgreSQL user |
| `POSTGRES_PASSWORD` | *(required)* | PostgreSQL password |
| `POSTGRES_DB` | `shortlink` | PostgreSQL database name |
| `DATABASE_URL` | *(required)* | SQLAlchemy async DSN (`postgresql+asyncpg://...`) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL |
| `SAFE_BROWSING_API_KEY` | `""` | Optional Google Safe Browsing Lookup API key (skipped when empty) |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `60` | Session JWT lifetime in minutes |
| `TRUSTED_PROXY_IPS` | `""` | Comma-separated explicit IPs/CIDRs allowed to supply `X-Forwarded-For` (`*` rejected) |
| `LOG_LEVEL` | `INFO` | Root structured JSON log level (`httpx`/`httpcore` pinned to `WARNING`) |
| `ENABLE_SERVER_TIMING` | `false` | Emits `Server-Timing: app;dur=<ms>` on `GET` `302`/`404`/`410` (enabled only in `docker-compose.loadtest.yml`) |
| `HEALTH_DETAILS_TOKEN` | `""` | Enables internal `GET /health/details` (requires matching `X-Health-Token`; `404` when empty/wrong) |
| `REDIRECT_RATE_LIMIT_PER_MIN` | `300` | Per-IP redirect rate limit per minute (override only via `docker-compose.loadtest.yml`) |
| `UVICORN_WORKERS` | `4` | Number of Uvicorn worker processes in the `app` container |
| `WORKER_BATCH_SIZE` | `2500` | Redis Stream batch size per analytics worker transaction |
| `WORKER_CLAIM_MIN_IDLE_MS` | `60000` | `XAUTOCLAIM` min idle ms before reclaiming abandoned entries (protects live batches) |
| `WORKER_CLAIM_INTERVAL_SECONDS` | `30.0` | Seconds between `XAUTOCLAIM` and lag-warning checks |
| `WORKER_CONSUMER_NAME` | `""` | Optional consumer name override (defaults to unique container hostname) |
| `CLICK_EVENT_RETENTION_DAYS` | `90` | Raw `click_events` partition retention before verified rollup + drop |
| `STREAM_LAG_WARN_THRESHOLD` | `5000` | Consumer-group lag warning threshold |
| `STREAM_PENDING_WARN_THRESHOLD` | `5000` | Consumer-group pending warning threshold |
| `DB_POOL_SIZE` | `8` | SQLAlchemy persistent pool size per `app` worker |
| `DB_MAX_OVERFLOW` | `8` | SQLAlchemy burst overflow per `app` worker |
| `WORKER_DB_POOL_SIZE` | `4` | SQLAlchemy persistent pool size per `worker` replica |
| `WORKER_DB_MAX_OVERFLOW` | `4` | SQLAlchemy burst overflow per `worker` replica |
| `REDIS_MAX_CONNECTIONS` | `100` | Redis connection pool cap per `app` worker |
| `WORKER_REDIS_MAX_CONNECTIONS` | `20` | Redis connection pool cap per `worker` replica |

## Connection pool sizing

- **PostgreSQL** (default `max_connections = 100`):
  `UVICORN_WORKERS × (DB_POOL_SIZE + DB_MAX_OVERFLOW) + 2 × (WORKER_DB_POOL_SIZE + WORKER_DB_MAX_OVERFLOW) = 4 × (8 + 8) + 2 × (4 + 4) = 80 < 100` (leaves `20` connections headroom for migrations, health checks, and admin sessions). `partition-manager` opens at most `+2` transient connections once daily and disposes its engine immediately.
- **Redis** (default `maxclients = 10000`):
  `4 × 100 + 2 × 20 = 440 << 10000`.

## Partitioning & retention maintenance

`click_events` is range-partitioned by UTC month (`click_events_YYYY_MM`, `PK = (id, clicked_at)`) with `click_events_default` as a safety net, and `click_daily_rollups` preserves long-term daily totals. `urls` sets `fillfactor = 80` for HOT updates on `click_count` (**note:** `fillfactor = 80` only affects newly written heap pages; existing pages only pick it up when rewritten, e.g. via `pg_repack` or `VACUUM FULL`).

Compose runs a `partition-manager` service (`python -m app.worker.manage_partitions --interval-seconds 86400`) once at startup and daily thereafter, logging one JSON summary line per run. Manual commands:

```bash
# Dry-run or apply: create next 3 months, drain default if non-empty, roll up days >2d old,
# and drop partitions older than CLICK_EVENT_RETENTION_DAYS only after rollup verification.
docker compose exec app python -m app.worker.manage_partitions --dry-run
docker compose exec app python -m app.worker.manage_partitions --months-ahead 3 --retention-days 90
```

**Migration timing & maintenance window (`a1b2c3d4e5f6_partition_click_events_and_rollups`):**
Measured on a temporary `3,000,000`-row database across 3 months (AMD Ryzen 5 5625U, tuned Compose Postgres):
- `alembic upgrade head` (`6d34c7d743a9 → a1b2c3d4e5f6`): **`67.97 s`** (`3,000,000` rows preserved)
- `alembic downgrade 6d34c7d743a9`: **`73.44 s`** (`3,000,000` rows preserved)

Because this migration holds `ACCESS EXCLUSIVE` locks while renaming `click_events`, copying all existing rows, and rebuilding indexes, **run it in a maintenance window** on large production tables.

**PostgreSQL Compose tuning:** `shared_buffers=512MB`, `effective_cache_size=2GB`, `work_mem=8MB`, `maintenance_work_mem=128MB`, `wal_buffers=16MB`, `min_wal_size=256MB`, `max_wal_size=2GB`, `checkpoint_completion_target=0.9`, `random_page_cost=1.1`. **`synchronous_commit=on`** is kept for crash durability (setting it `off` increases write throughput at the risk of losing the last ~hundreds of ms of committed transactions on an unclean crash).

## Linting, testing, and coverage

The runtime Docker image runs as non-root user `app` without dev dependencies. Build the `test` stage to run lint, tests, and coverage locally against Docker services:

```bash
docker build --target test -t shortlink-test .
docker run --rm --network shortlink_default --env-file .env \
  -e REDIS_URL="redis://redis:6379/0" \
  -e TEST_REDIS_URL="redis://redis:6379/1" \
  -e COVERAGE_FILE="/tmp/.coverage" \
  -v "$PWD:/app" shortlink-test sh -c '
    export DATABASE_URL="postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@postgres:5432/${POSTGRES_DB}"
    ruff check --no-cache .
    ruff format --no-cache --check .
    pytest -o cache_dir=/tmp/pytest_cache --cov=app/services --cov-branch --cov-fail-under=80 --cov-report=term-missing
  '
```

- Automated tests isolate Postgres in `shortlink_test` and Redis in DB `/1` (`FLUSHDB` only, guarded by `pytest.exit` if misconfigured), assert every non-stream Redis key has a positive TTL while `clicks` does not, verify `503` is scoped strictly to DB errors (resolver `gaierror`, Redis errors, and outbound HTTP errors do not `503`), confirm login fails closed (`503 + Retry-After`) while `create`/`redirect` stay fail-open when Redis is down, test monthly partitioning + missed-month default drain + verified rollup-before-drop, test 2 concurrent workers with abandoned-batch recovery, test `/health/details` token auth, and test `ENABLE_SERVER_TIMING`.
- Current branch coverage on `app/services`: **87.54%** (`134 passed`, zero `# pragma: no cover`).

## Security verification (`TRUSTED_PROXY_IPS`)

Tested live against the running `app` container with `-H "X-Forwarded-For: 203.0.113.77"`:

| `TRUSTED_PROXY_IPS` | Status | Redis rate-limit key written | Outcome |
|---------------------|--------|------------------------------|---------|
| `""` (empty/unset, default) | `302` | `rl:redirect:172.19.0.1:29973323` | Spoofed `X-Forwarded-For` ignored; direct peer IP used |
| `"172.16.0.0/12"` | `302` | `rl:redirect:203.0.113.77:29973324` | Trusted proxy header honored |

## Load test results

### Test environment

- **Hardware:** AMD Ryzen 5 5625U (6 cores / 12 threads), 16 GiB RAM, Linux 7.0.0-38-generic
- **Docker:** Engine 29.10.0, 12 CPUs / ~14.5 GiB available (Redis currently configured with `--maxmemory 512mb --maxmemory-policy volatile-lru`; no CPU/RAM cap on `app`/`worker`/`postgres`)
- **Workload:** Locust 2.48.0 (`--headless --processes 4`), Zipf distribution (`s=1.2`) over `2,000` pre-warmed short codes + `2%` random unknown codes (`404` negative-cache path), using `docker-compose.loadtest.yml` (**synthetic single-IP benchmarks only — never use in production**). Follow-up runs isolate data under disabled user `loadtest@shortlink.local` with prefix `lt_0000`–`lt_1999` (cleaned afterwards with `python -m loadtest.cleanup`).

### Results (client-side vs server-side latency)

Client-side percentiles are measured by Locust over the Docker network; server-side percentiles are computed from exact `Server-Timing: app;dur=<ms>` response headers aggregated via fixed-bucket histograms across all 4 Locust workers (`app/core/security_headers.py`, emitted on `GET` `302`/`404`/`410` only — never on auth endpoints).

| Run | `GET /{code}` req/s | Agg req/s | Client p50 / p95 / p99 | Server p50 / p95 / p99 | Server max | Failures |
|-----|---------------------|-----------|------------------------|------------------------|------------|----------|
| 20s warm (`u=80`, 3 RTTs, `256mb allkeys-lru`) | 1,981.56 | 2,022.36 | 38 / 50 / 62 ms | *(pre-`Server-Timing`)* | — | 0.00% |
| 20s warm (`u=80`, 1-RTT Lua, `256mb allkeys-lru`) | **2,330.99** | **2,378.96** | 30 / 44 / 69 ms | *(pre-`Server-Timing`)* | — | **0.00%** |
| 30s fixed-rate (`u=120`, `10 rps/u`, `512mb volatile-lru`) | 1,151.61 | 1,177.56 | 18 / 47 / 90 ms | *(pre-`Server-Timing`)* | — | **0.00%** |
| 15s saturation spike (`u=200`, unbounded, `512mb volatile-lru`) | 1,824.78 | 1,860.54 | 97 / 150 / 180 ms *(230 agg)* | *(pre-`Server-Timing`)* | — | **0.00%** |
| **10-min fixed-rate** (`u=120`, `10 rps/u`, `718,047` reqs) | 1,172.56 | **1,196.55** | **7 / 34 / 81 ms** | **4.8 / 26.0 / 61.0 ms** *(avg 8.58)* | 263.83 ms | **0.00%** |
| **30-min soak (pre-M10)** (`u=120`, `10 rps/u`, `2,127,687` reqs, 1 worker) | 1,158.45 | 1,181.97 | 14 / 97 / 140 ms | 9.6 / 81.0 / 117.0 ms *(avg 19.91)* | 595.32 ms | 0.00% |
| **60-min soak (M10)** (`u=120`, `10 rps/u`, `4,235,205` reqs, 2 workers, `4.33M → 8.44M` rows) | 1,152.95 | **1,176.43** | **14 / 110 / 140 ms** | **9.5 / 96.0 / 120.0 ms** *(avg 26.23)* | **393.51 ms** | **0.00%** |

`GET /{unknown}` (`404` negative-cache path) in the sustained runs:
- **10-min (`14,395` reqs):** client `12 / 48 / 110 ms` (max `334 ms`) · server `9.8 / 40.8 / 91.0 ms` (avg `15.11`, max `291.95 ms`).
- **30-min pre-M10 (`42,338` reqs):** client `24 / 160 / 210 ms` (max `893 ms`) · server `19.2 / 139.0 / 194.0 ms` (avg `35.34`, max `817.74 ms`).
- **60-min M10 (`84,527` reqs):** client `22 / 180 / 220 ms` (max `387 ms`) · server `18.3 / 163.0 / 201.0 ms` (avg `46.06`, max `374.49 ms`).

### M10 Analytics scalability benchmarks

- **FK overhead (`100,000` partitioned `unnest` inserts, batch `2,500`, `synchronous_commit=on`):**
  - With FK to `urls`: `3.24 s` (**`30.9k events/s`** / `30,862.6`)
  - Without FK: `1.028 s` (**`97k events/s`** / `97,253.0`, `+215.1%` / `3.15×` faster). **Decision:** FK is **kept** for DB-level integrity; revisit only if a benchmark at **`5k+` events/s** shows it as the bottleneck.
- **Separate drain benchmarks (load stopped before starting workers):**

| Configuration | Backlog | Drain time | Wall-clock events/s | Steady-state events/s | Worker CPU | Postgres CPU |
|---------------|---------|------------|---------------------|-----------------------|------------|--------------|
| Before: 1 worker, 500-row ORM loop, unpartitioned, default PG | `66,326` | `30.92 s` | `2,145.2 /s` | `~2,582 /s` | `74–76%` | `23–39%` |
| After: 1 worker, 2,500-row `unnest`, partitioned, `fillfactor=80`, tuned PG | `66,081` | `10.21 s` | **`6,473.4 /s`** *(3.02×)* | **`~11,138 /s`** | `63%` | `34–35%` |
| After: 2 workers on top of `4.33M` seeded rows (`match: true`, zero deadlocks) | `90,311` | `8.25 s` | **`10,949.4 /s`** *(5.10×)* | **`~17,413 /s`** | `63%` + `66%` | `65%` |

- **M10 60-minute soak (`4,332,419` seeded rows across 3 monthly partitions → `~8.44M` rows):**
  - **Exact reconciliation:** `expected_302 = 4,150,678`, **`db_click_delta = 4,150,678`** (`match: true`), `pending = 0`, `lag = 0`, `drain_seconds = 0.0`. Zero deadlocks, zero worker errors, zero failed HTTP requests across `4,235,205` requests.
  - **Lag stayed flat (62 samples, 60s interval):** `max_lag = 26` (vs `< 5,000` target), `max_pending = 38`, `cache_hit_ratio = 0.9551` (interval `94.61%–100%`), `redis_connected_clients = 91–113`, `pg_active_connections = 16–20`.
  - **Memory plateau (zero leaks):** `app` `309.1 → 316.1 MiB`, `worker-1` `55.21 → 59.75 MiB`, `worker-2` `55.24 → 59.34 MiB`, `postgres` `683.5 → 724.5 MiB`, `redis` plateaued flat at **`143.48M–145.20M`** (`stream_xlen` `1,000,000–1,000,026`).
  - **Stream-lag warning refinement (post-soak):** During the soak, `xlen >= 800k` triggered warnings even while `lag=0, pending=0` (because `MAXLEN ~ 1,000,000` retains acked entries). `check_stream_health` now warns strictly on `lag`/`pending` thresholds, plus a dedicated trimming-risk `WARNING` when `lag > 50%` of `MAXLEN` (`500,000`).

- **Honest verdict on `p99 < 50 ms`:** The PRD §4 stretch target of **server-side `p99 < 50 ms` is NOT met** on this single 6C/12T laptop (`61.0 ms` over 10 min, `117.0 ms` pre-M10 30-min soak, **`120.0 ms`** M10 60-min soak at `4.33M → 8.44M` rows with Locust + 4 Uvicorn + 2 workers + Postgres + Redis sharing one host). Server-side **p50 (`4.8–9.5 ms`)** and 10-min **p95 (`26.0 ms`)** stay well under `50 ms`, and error rate stayed **`0.00%`** across `>7M` total sustained requests. Under `u=200` saturation, throughput drops to `1,861` agg rps and client p99 reaches `180 ms` (`230 ms` agg); `5,000 rps` exceeds a single dev box.
- **10-min & 30-min soak resource behavior (60s polling):**
  - **10-min (`703,652` `302`s):** `db_click_delta = 703,654` (`+2` in-flight at shutdown), `pending = 0`, `lag = 0`, `drain_seconds = 0.0`, hit ratio `92.85%–93.43%` (`0.9307` overall), `redis_connected_clients = 113–114`, `pg_active_connections = 16–18`. Redis memory grew linearly `2.22M → 102.58M` (`101.73M` post-drain) from `703,659` stream entries. Container RSS: `app` `311.4 → 320.1 MiB`, `worker` `56.12 → 62.61 MiB`, `postgres` `48.96 → 203.6 MiB`, `redis` `7.63 → 108.8 MiB`.
  - **30-min soak (`2,085,349` `302`s, continuing from `703,659` stream entries):**
    - **`MAXLEN ~ 1,000,000` plateau verified:** `stream_xlen` hit `1,000,026` at `t=300 s` and stayed flat at `1,000,000–1,000,027`; Redis memory plateaued flat at **`143.51M–145.20M`** (no leak).
    - **Flat app/worker memory & connections:** `app` `317.6 → 318.4 MiB`, `worker` `62.36 → 64.64 MiB`, `postgres` `198.4 → 215.6 MiB`, `redis` `109.2 → 153.3 MiB`; `redis_connected_clients = 114–117`, `pg_active_connections = 17–20`, hit ratio `92.24%–93.43%` (`0.9285` overall).
    - **Single-worker backlog finding (`t=720 s` onward):** From `t=0–660 s`, the single worker kept pace (`pending = 24–119`, `lag = 2–69`). Once unpartitioned `click_events` passed `~1.55M` rows (`t=720 s`), single-worker throughput dipped to `~942–1,080 events/s` while traffic stayed `~1,158/s`, so `stream_lag` grew steadily to **`124,771`** (`pending = 500`, one full batch) at `t=1,801.8 s`. Once load stopped, the worker drained all `124,771` entries in **`32.09 s`** (`~3,888 events/s`), reconciling `db_click_delta = 2,085,352` vs `expected_302 = 2,085,349` (`+3` in-flight at shutdown, zero dropped events).
    - **Production implication:** Partition `click_events` by month, batch `UPDATE urls` into one `unnest` query, and run multiple consumers in `analytics_workers` when sustaining ≥ `1,000 rps` against large tables so lag never approaches `MAXLEN ~ 1,000,000`.
- **Optimizations made:**
  1. Replaced Starlette `BaseHTTPMiddleware` with pure ASGI middleware (`SecurityHeadersAndCsrfMiddleware`) and disabled duplicate Uvicorn access logs (`--no-access-log`); successful `302` redirects are not logged at `INFO`.
  2. Configured 4 Uvicorn worker processes with bounded SQLAlchemy/Redis pools matching the `max_connections` invariant.
  3. Combined redirect rate limiting (`INCR` + `EXPIRE`), cache lookup (`url:{code}` with precedence over `miss:{code}`), and conditional `XADD clicks` (for active links without expiry) into one atomic Lua script, cutting Redis round trips from **3 → 1** (`+17.6%` throughput, `-21%` p50, `-12%` p95).
- **Redis eviction policy & stream buffer (`MAXLEN ~ 1,000,000`):**
  - `docker-compose.yml` configures `--maxmemory 512mb --maxmemory-policy volatile-lru`. Every non-stream key (`url:{code}`, `miss:{code}`, `rl:*`) sets a positive TTL so Redis LRU-evicts cache/rate-limit keys under pressure; the `clicks` stream has **no TTL** so unprocessed click events are not evicted.
  - Measured payload overhead is **`~148 bytes/event`** (`46,747` entries used `6.60 MiB`), so `MAXLEN ~ 1,000,000` buffers **`~141 MiB`**:
    - Workers stopped: **~13.9 min** at `1,200 rps`, **~7.1 min** at `2,331 rps`, **~3.3 min** at `5,000 rps`.
    - Workers merely lagging by `D` events/s: trimming begins after **`~1,000,000 / D` seconds**.
  - In production, isolate the `clicks` stream on a dedicated Redis instance with `noeviction`.

### Failure drills (under load)

| Drill | Workload | Result | Recovery |
|-------|----------|--------|----------|
| Stop `redis` mid-run | Locust 2 procs, 20 users, 8s | `5,439` reqs, **`0.00%` failures**, degraded to Postgres fallback (`675 req/s`, p50 `24 ms`, p95 `62 ms`, max `557 ms` at cutover due to `0.5s` Redis timeout) | `docker compose start redis` → `/health` returned `ok` immediately |
| Stop `worker` during load | Locust 2 procs, 40 users, 8s | `19,976` reqs, **`0.00%` failures**, `2,479.79 req/s`, p50 `12 ms`, p95 `19 ms`, backlog queued (`lag = 19,574`, `pending = 0`) | `docker compose start worker` → drained all `19,574` events in **`9.33 s`** (`~2,098 events/s` incl. startup) to `lag = 0, pending = 0` |
| Restart `postgres` mid-run *(prior to `503` handler)* | Locust 2 procs, 40 users, 8s | `16,492` reqs (`2,047.46 req/s`, p50 `15 ms`, p95 `26 ms`). Warm `GET /{code}`: `16,122 / 16,134` succeeded (`0` HTTP 500s; `12` socket resets during container restart). Cold `GET /{unknown}`: `63` HTTP `500` + `2` resets during the ~1.5s DB outage | Recovered automatically with **no `app` restart**; `/health` returned `ok` |
| Stop `postgres` *(scoped DB-only `503` handler via `DatabaseUnavailableError`)* | Targeted `curl` (JSON + `Accept: text/html`) on cold misses | Both returned **`503 Service Unavailable`** with **`Retry-After: 2`** (JSON `SERVICE_UNAVAILABLE` and HTML `errors/503.html`), zero `500`s | `docker compose start postgres` → `/health` returned `ok` |

## Documentation

- [PRD](docs/PRD.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Wireframes](docs/WIREFRAMES.md)
- [Milestones](docs/MILESTONES.md)
- [Setup Guide](docs/SETUP.md)
- [Review & Testing Guide](docs/REVIEW_AND_TESTING.md)
- [Load Test Guide](loadtest/README.md)
