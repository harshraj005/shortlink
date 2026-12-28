# System Design — ShortLink

## 1. Capacity estimation

**Assumptions:** 1M new URLs/day · 100M redirects/day · 500 B avg URL · 7-char code · 100:1 read:write.

| Metric | Calculation | Result |
|--------|-------------|--------|
| Write QPS (avg) | 1,000,000 / 86,400 | ~12 /sec |
| Read QPS (avg) | 100,000,000 / 86,400 | ~1,160 /sec |
| Peak read QPS (×4) | 1,160 × 4 | ~4,600 /sec (design for 5K) |
| URLs over 5 years | 1M × 365 × 5 | ~1.8 billion |
| Storage per row | ~500 B URL + ~100 B metadata/indexes | ~600 B |
| Storage, 1 year | 365M × 600 B | ~220 GB |
| Storage, 5 years | 1.8B × 600 B | ~1.1 TB |
| Click events | 100M/day × ~80 B | ~8 GB/day (~2.9 TB/yr), so aggregate and expire raw events |
| Code space | 62^7 | ~3.5 trillion (covers 5 years ~1,900× over) |
| Egress bandwidth (redirect) | 1,160/s × ~0.5 KB | ~0.6 MB/s (trivial) |
| Ingress bandwidth (create) | 12/s × 0.5 KB | ~6 KB/s |
| Cache size | 20% of daily distinct hot URLs; ~20M × 500 B | ~10 GB |

**What the numbers tell us**
- It's a *read-heavy, small-payload* system. Redirects must be served from **Redis**, not Postgres.
- 12 writes/sec is trivial for Postgres. Storage (~1 TB) is the long-term concern, so use indexes wisely and plan partitioning.
- The **click event firehose** (100M/day) is the real write load. Keep it off the redirect path and batch it.

## 2. High-level architecture

```mermaid
flowchart LR
    U[Browser / Client] --> LB[Load Balancer / Reverse Proxy]
    LB --> A1[FastAPI instance 1]
    LB --> A2[FastAPI instance N]
    A1 --> R[(Redis: cache + rate limit + click stream)]
    A2 --> R
    A1 --> PG[(PostgreSQL primary)]
    A2 --> PG
    PG --> RR[(Read replica - later)]
    R --> W[Analytics worker]
    W --> PG
```

**MVP deployment:** Docker Compose with `app`, `worker`, `partition-manager`, `postgres`, `redis`. The same design scales horizontally by adding app instances behind a load balancer.

**Prod-like verification stack (`docker-compose.prod-like.yml`, never used for dev):**
- **Nginx edge (`deploy/nginx/nginx.conf`):** fronts `3` `app` replicas (`UVICORN_WORKERS=2`, `cpus: "1.5"`, `mem_limit: 512m`, `DB_POOL_SIZE=4`, `DB_MAX_OVERFLOW=4` → `64 < 100` Postgres connections) over a keepalive (`128`) upstream, overwrites `X-Forwarded-For` with `$remote_addr` (`TRUSTED_PROXY_IPS=172.30.0.0/24`), sets `gzip off` and `client_max_body_size 1m`, denies `/health/details` and `/metrics` (`404`), and enforces a coarse edge `limit_req` (`rate=20r/s burst=40 nodelay`). A separate `deploy/nginx/nginx.loadtest.conf` (mounted only by `docker-compose.prod-like.loadtest.yml`) relaxes `limit_req` for single-IP synthetic benchmarks.
- **Observability (internal only):** `prometheus-client` runs in multiprocess mode (`PROMETHEUS_MULTIPROC_DIR`) on internal port `9100` (`app/core/metrics_server.py`, never published or routed via Nginx), exposing `shortlink_redirects_total{outcome}`, `shortlink_redirect_cache_events_total{result}`, `shortlink_redirect_duration_seconds{path_type}` (buckets `1..1000 ms` including `5/10/25/50/75/100 ms`), `shortlink_http_requests_total{method,status_code}` (no `path` label), and `shortlink_db_pool_{size,checked_out,overflow}` (`livesum`). Scraped alongside `postgres_exporter`, `redis_exporter` (`--check-streams=clicks`), and `cadvisor` (parameterized `${DOCKER_ROOT_DIR:-/var/lib/docker}` for Snap Docker; exports root cgroup only without `privileged: true`). Prometheus (`127.0.0.1:9090`) and Grafana (`127.0.0.1:3000`, password from `GRAFANA_ADMIN_PASSWORD`) bind loopback only.
- **Multi-machine load guide:** see [LOCAL_REALISTIC_TESTING.md](LOCAL_REALISTIC_TESTING.md).

## 3. Key flows

### Create short URL
1. Authenticate user, rate-limit, validate URL (scheme, length, host rules, blocklist).
2. If custom alias: validate format and reserved words, then insert (unique constraint decides availability).
3. Else generate a random 7-char Base62 code and insert. On unique violation, retry (max 5).
4. Return `short_url`. Optionally warm the cache.

### Redirect (hot path)
1. `GET /{code}` → execute a single atomic Redis Lua round trip (`app/services/redirect_hot_path.py`):
   - Enforce fixed-window per-IP rate limiting (`INCR` + `EXPIRE` on `rl:redirect:{ip}:{window}`).
   - Look up `url:{code}` (takes precedence over `miss:{code}`).
   - If `url:{code}` is `active` with `expires_at == null`, atomically `XADD clicks` (`MAXLEN ~ 1,000,000`) and return `302`.
   - If `url:{code}` has `expires_at != null` (or non-active status), return `HIT_NEEDS_CHECK` so Python validates UTC expiry (returning `410` if expired/disabled or calling `publish_click()` then `302` if still active).
   - If `miss:{code}` is present → **404**.
2. **Miss or Redis error:** fall back to Postgres (indexed lookup on `code`), populate Redis (TTL = min(24h, time-to-expiry)), publish the click (fire-and-forget), and redirect `302`. Negative-cache unknown codes briefly (60 s) to stop scan abuse.
3. Disabled/deleted/expired → **410**. Unknown → **404**. PostgreSQL unavailable (connection/DNS/pool timeout errors) → **503** with `Retry-After: 2`.

### Disable / delete
Update Postgres, then **delete the Redis key** (or write a tombstone) so the change takes effect immediately.

### Analytics
Redirect handler → `XADD clicks` → worker reads batches (e.g. 500 events or 2 s) → bulk insert into `click_events` and `UPDATE urls SET click_count = click_count + n, last_accessed_at = ...` grouped by URL in a single Postgres transaction, then `XACK`. Delivery is **at-least-once**: if a worker crashes in the narrow window between Postgres `COMMIT` and Redis `XACK`, that batch is re-delivered on recovery and `click_count` may slightly overcount.

## 4. Short code generation

| Option | Pros | Cons | Decision |
|--------|------|------|----------|
| Random Base62 + unique constraint + retry | Simple, non-guessable, no coordination | Tiny collision chance (retry handles it) | **MVP choice** |
| Hash (MD5/SHA) of URL, truncated | Deterministic dedupe | Collisions; same URL = same code across users | No |
| Counter/sequence → Base62 | No collisions | Sequential, so guessable; needs coordination at scale | Later: with a Feistel/shuffle for obfuscation |
| Key Generation Service (pre-generated pool) | Fastest writes at huge scale | More moving parts | Future scale-up |

Collision math: at 1.8B stored codes in a 3.5T space, P(collision per attempt) ≈ 0.05%, so one retry nearly always suffices. The **DB unique index is the real guarantee**; app-level checks are not enough.

## 5. Database schema (PostgreSQL)

```sql
CREATE EXTENSION IF NOT EXISTS citext;

CREATE TABLE users (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  email         CITEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  is_active     BOOLEAN NOT NULL DEFAULT TRUE,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE urls (
  id               BIGSERIAL PRIMARY KEY,
  code             VARCHAR(32) NOT NULL UNIQUE,         -- short code or custom alias
  long_url         TEXT NOT NULL,
  user_id          UUID REFERENCES users(id),
  is_custom        BOOLEAN NOT NULL DEFAULT FALSE,
  status           VARCHAR(10) NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active','disabled','deleted')),
  expires_at       TIMESTAMPTZ,
  click_count      BIGINT NOT NULL DEFAULT 0,
  last_accessed_at TIMESTAMPTZ,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
) WITH (fillfactor = 80);  -- newly written heap pages reserve space for HOT updates on click_count / last_accessed_at
CREATE INDEX idx_urls_user_created ON urls (user_id, created_at DESC);
CREATE INDEX idx_urls_expires ON urls (expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE click_events (
  id          BIGSERIAL NOT NULL,
  url_id      BIGINT NOT NULL REFERENCES urls(id),
  clicked_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  referrer    TEXT,
  user_agent  TEXT,
  ip_hash     TEXT,           -- salted hash, never raw IP
  PRIMARY KEY (id, clicked_at)
) PARTITION BY RANGE (clicked_at);
CREATE INDEX idx_clicks_url_time ON click_events (url_id, clicked_at DESC);
CREATE TABLE click_events_default PARTITION OF click_events DEFAULT;
-- Monthly UTC partitions click_events_YYYY_MM managed by python -m app.worker.manage_partitions

CREATE TABLE click_daily_rollups (
  url_id      BIGINT NOT NULL REFERENCES urls(id),
  day         DATE NOT NULL,
  click_count BIGINT NOT NULL DEFAULT 0,
  PRIMARY KEY (url_id, day)
);
CREATE INDEX idx_click_daily_rollups_day ON click_daily_rollups (day);
```

**Partitioning, retention & FK benchmark notes:**
- `click_events` is range-partitioned by UTC month (`click_events_YYYY_MM`) with `click_events_default` as a safety net. `python -m app.worker.manage_partitions` creates the next 3 months ahead, warns at `WARNING` if `click_events_default` is non-empty, moves any overlapping rows out of `default` into the new partition inside a single transaction, idempotently upserts `click_daily_rollups` (`ON CONFLICT (url_id, day) DO UPDATE SET click_count = EXCLUDED.click_count`) for UTC days strictly older than 2 days, and drops expired partitions (`CLICK_EVENT_RETENTION_DAYS`, default `90`) **only after verifying** rollup totals match raw counts.
- **Measured `click_events` FK overhead** (`100,000` partitioned `unnest` inserts, batch `2,500`, `synchronous_commit=on`): **`30.9k events/s` (`30,862.6`) with FK** vs **`97k events/s` (`97,253.0`) without FK** (`+215.1%` / `3.15×`). **Decision:** keep the `click_events.url_id → urls(id)` FK for DB-level referential integrity; revisit dropping it only if a future benchmark at **`5k+` events/s** shows it as the bottleneck.
- **`fillfactor = 80` caveat:** setting `fillfactor = 80` on `urls` only affects **newly written heap pages**. Existing pages are not rewritten automatically and only gain free space over time or after a rewrite (`pg_repack` / `VACUUM FULL`).
- **PostgreSQL tuning & durability:** Compose sets `shared_buffers=512MB`, `effective_cache_size=2GB`, `work_mem=8MB`, `maintenance_work_mem=128MB`, `wal_buffers=16MB`, `min_wal_size=256MB`, `max_wal_size=2GB`, `checkpoint_completion_target=0.9`, and `random_page_cost=1.1`. `synchronous_commit` remains **`on`** (no committed-transaction loss on crash; setting it `off` improves commit latency at the risk of losing the last few hundred ms of committed writes on an unclean shutdown).
- **Further scaling:** add read replicas for dashboard queries, and shard `urls` by hash of `code` if it outgrows one node.

## 6. Redis key design

| Key | Value | TTL |
|-----|-------|-----|
| `url:{code}` | JSON `{long_url, status, expires_at, id}` | ≤ 24 h, capped at link expiry |
| `miss:{code}` | `1` (negative cache) | 60 s |
| `rl:{scope}:{identifier}:{window}` | counter | window length |
| `clicks` (Stream) | click event fields | no TTL; trimmed (`MAXLEN ~ 1,000,000`) |

Eviction policy: `volatile-lru` with `--maxmemory 512mb` (Compose default). Every non-stream key written by the app (`url:{code}`, `miss:{code}`, `rl:*`) sets a positive TTL so it is eligible for LRU eviction; `clicks` has no TTL so Redis will not evict unprocessed click events under memory pressure.

**Stream buffer sizing & trimming drop point:** Measured payload overhead is `~148 bytes/event`, so `MAXLEN ~ 1,000,000` requires `~141 MiB` (verified live over 30-min and 60-min soaks: `stream_xlen` plateaus at `1,000,000–1,000,027`, Redis memory plateaus flat at `143.5–145.2M`). Unprocessed events begin being trimmed once **`lag >= CLICKS_STREAM_MAXLEN` (~1,000,000)**:
- If all workers are **stopped**: `~13.9 min` at `1,200 rps`, `~7.1 min` at `2,331 rps`, `~3.3 min` at `5,000 rps`.
- If workers are merely **behind** (net deficit `D` events/s): `~1,000,000 / D` seconds (e.g., at a `200 events/s` deficit, `~83 min`).

In production, isolate `clicks` on a dedicated Redis instance configured with `noeviction` so cache growth and analytics durability never contend for the same memory ceiling.

## 7. API design

Base path `/api/v1`. JSON in/out. Auth via httpOnly session cookie (UI) or `Authorization: Bearer` (API).

| Method | Path | Description |
|--------|------|-------------|
| POST | `/auth/register` | `{email, password}` → 201 |
| POST | `/auth/login` | sets session cookie |
| POST | `/auth/logout` | clears cookie |
| GET | `/auth/me` | current user |
| POST | `/urls` | `{long_url, custom_alias?, expires_at?}` → 201 `{code, short_url, ...}` |
| GET | `/urls?page=&q=&status=` | list own links |
| GET | `/urls/{code}` | details |
| PATCH | `/urls/{code}` | `{status?, expires_at?}` |
| DELETE | `/urls/{code}` | soft delete → 204 |
| GET | `/urls/{code}/analytics?days=30` | totals, daily series, recent clicks |
| GET | `/{code}` | **302** redirect (404 / 410 on failure) |
| GET | `/health` | liveness + DB/Redis check |

Error shape: `{"error": {"code": "ALIAS_TAKEN", "message": "..."}}`. Status codes: 400/422 validation, 401, 403, 404, 409 alias taken, 410 expired/disabled, 429 rate limited.

**Reserved aliases:** `api, login, logout, register, dashboard, static, health, docs, openapi.json, admin, favicon.ico, robots.txt`.

## 8. Security design

- **URL validation:** only `http`/`https`, max 2048 chars, no credentials in URL, reject `localhost`, `*.local`, `*.internal`, private/link-local/loopback IPs (both literal and after async create-time DNS resolution), and the app's own domain (prevents redirect loops). DNS resolution errors/timeouts fail open so transient DNS glitches do not block valid links; create-time DNS checks do not prevent later DNS rebinding (mitigated because redirects return `302` to the visitor rather than fetching server-side).
- **Malicious links:** domain blocklist (`app/core/blocklist.txt`), optional Google Safe Browsing Lookup API check on create (key in `.env`, 2 s timeout, fails open on timeout/5xx). Future work: migrate to the Safe Browsing Update API (local hash-prefix database) to eliminate per-create external API dependency.
- **Rate limits (Redis) and outage behavior:** create 30/hour/user; login 5/min/IP+email; redirects 300/min/IP (generous); global per-IP cap at the proxy. All rate limits depend on Redis:
  - **Login (`POST /api/v1/auth/login` and web `POST /login`):** explicitly **fails closed** (`LOGIN_RATE_LIMIT_FAIL_OPEN = False`), returning **`503 Service Unavailable`** with `Retry-After: 5` when Redis is down so brute-force protection is never bypassed during an outage.
  - **Redirects (`GET /{code}`):** explicitly **fail open** (`REDIRECT_RATE_LIMIT_FAIL_OPEN = True`) so visitors keep resolving short links from Postgres.
  - **Create (`POST /api/v1/urls` and web create):** explicitly **fail open** (`CREATE_RATE_LIMIT_FAIL_OPEN = True`), logging a `WARNING` with `scope=create, fail_open=True` and exception type only (never IPs, emails, or URLs).
  - **Production mitigation:** Because Redis outages temporarily disable create quotas and redirect caps, configure a coarse per-IP rate limit at the reverse proxy/edge (e.g., Nginx or CDN) in production.
- **Auth:** argon2 hashing, httpOnly + Secure + SameSite=Lax cookie, CSRF token on UI forms, constant-time login failure messages.
- **Privacy:** store only a salted hash of the visitor IP.
- **Headers:** `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`, strict `Content-Security-Policy` on API responses (`default-src 'self'; frame-ancestors 'none'`) and UI pages (no `'unsafe-inline'` in `script-src`, pinned `htmx` with SRI).
- **Web UI CDN limitation (known production trade-off):** The MVP uses the Tailwind Play CDN for styling (`style-src 'self' 'unsafe-inline'`) and `unpkg.com` for pinned `htmx`. Before production launch, vendor `htmx` under `app/web/static/` and precompile Tailwind into a static CSS bundle so external CDNs and `'unsafe-inline'` styles can be removed from CSP.
- **Secrets:** env vars only; `.env` git-ignored.
- **Authorization:** every mutating endpoint checks `url.user_id == current_user.id`.

## 9. Availability and reliability

- Stateless app instances behind a load balancer; health checks on `/health`.
- Redis failure → fall back to Postgres (slower but correct). Analytics failure → drop events, never fail the redirect.
- Redis `volatile-lru` (`512mb`) ensures cache and rate-limit keys (all with TTLs) absorb memory pressure while the TTL-free `clicks` stream is protected from LRU eviction.
- PostgreSQL unavailability — scoped strictly to SQLAlchemy `OperationalError`/`InterfaceError`/`DBAPIError`/pool `TimeoutError` and `DatabaseUnavailableError` raised when opening an `asyncpg` connection in `app/db/session.py` — returns `503 Service Unavailable` with `Retry-After: 2` (JSON for API/default, HTML `errors/503.html` for browsers) instead of `500`. Resolver `socket.gaierror`, Redis errors, and outbound HTTP errors are never caught by this handler.
- Postgres: backups + PITR, then a streaming replica for failover and read scaling.
- Analytics workers run as **2 replicas** in the `analytics_workers` consumer group (`WORKER_BATCH_SIZE=2500`), inserting via a single `unnest` multi-row `INSERT ... JOIN urls ... RETURNING`, locking `urls` rows strictly in ascending `url_id` order (`FOR NO KEY UPDATE` to avoid conflicting with FK `KEY SHARE` checks and prevent deadlocks), and applying a single bulk `UPDATE urls ... FROM unnest(...)`.
- `XAUTOCLAIM` recovery uses `WORKER_CLAIM_MIN_IDLE_MS=60000` (60 s) so a live worker's active 2,500–5,000-row batch is not stolen during brief DB stalls, while dead consumers are reclaimed on startup and every `WORKER_CLAIM_INTERVAL_SECONDS=30.0`. Commit-then-`XACK` ordering provides at-least-once delivery; a crash between Postgres `COMMIT` and Redis `XACK` may replay that batch and slightly overcount `click_count`.
- Lag/pending monitoring: workers log `WARNING` on `lag > STREAM_LAG_WARN_THRESHOLD` (`5000`) or `pending > STREAM_PENDING_WARN_THRESHOLD` (`5000`) — **not** on `xlen`, because `MAXLEN ~ 1,000,000` intentionally retains ~1M already-acked entries — and log a dedicated trimming-risk `WARNING` when `lag > 50%` of `CLICKS_STREAM_MAXLEN` (`500,000`). Internal-only `GET /health/details` checks `X-Health-Token` against `HEALTH_DETAILS_TOKEN` using `secrets.compare_digest` (returns `404` when unset or mismatched, never logs the token) and exposes `{xlen, maxlen, pending, lag, lag_ratio, consumers, trim_risk, warn}`. Public `GET /health` omits internal stream metrics.
- `Server-Timing` on `GET` `302`/`404`/`410` is gated behind `ENABLE_SERVER_TIMING` (default `false` everywhere / off in production; latency benchmarks in M11 use the Prometheus histogram instead).
- Cache invalidation on every mutation to keep "short URL → correct URL" invariant.
- **Known operational note from M11 `FLUSHALL` drill:** `AnalyticsWorker.run()` calls `ensure_group()` only at startup, not on `NOGROUP` `ResponseError` inside the read loop. After a Redis `FLUSHALL`, workers log `Analytics worker error: ResponseError` until restarted (restarting immediately recreated `analytics_workers` and drained all `17,635` post-flush events to `lag=0`). Future improvement: handle `NOGROUP` in `run()` to call `ensure_group()` automatically.

### M11 Prod-Like Verification Summary (`host-contended, lower bound`)

Hardware: `AMD Ryzen 5 5625U with Radeon Graphics` (6C/12T), `14 GiB` RAM, Linux `7.0.0-38-generic`, Snap Docker (`DockerRootDir=/var/snap/docker/common/var-lib-docker`), **battery (`AC=0`), `scaling_governor=performance`**, single host running both k6 and stack (`3` `app` replicas × `1.5` CPU / `2` workers, `2` `worker` replicas, Nginx, Postgres, Redis, monitoring).

| Scenario | Target RPS | Actual RPS (`dropped`) | Checks (`0` = all ok) | Client p50 / p95 / p99 (ms) | Server p50 / p95 / p99 (ms, Prom) | Hit Ratio | Verdict |
|----------|------------|------------------------|------------------------|-----------------------------|-----------------------------------|-----------|---------|
| `steady_1200.js` (10m) | `1,200` | `1,151.81` (`28,284` / `3.93%`) | `100.00%` (`691,716`) | `104.25 / 1,690 / 2,360` | `8.69 / >1,000 / >1,000` | `0.9804` | **Not Met** |
| `ramp_5000.js` (2m, `20s`/step) | ramp `→ 5,000` | `1,001.82` avg (`187,513`) | `100.00%` (`121,479`) | `30.34 / 3,100 / 3,310` | `3.00 / 42.93 / 63.29` | `0.9800` | **Not Met** |
| `spike_1200_5000.js` (2.5m) | `1,200 → 5,000 → 1,200` | `1,160.10` avg (`232,614`) | `100.00%` (`175,384`) | `216.48 / 2,960 / 3,290` | `11.06 / 52.96 / 361.28` | `0.9806` | **Not Met** |
| `mixed_workload.js` (1m, valid logins) | `600` | `595.36` (`428`) | `100.00%` (`35,728`) | `5.43 / 537.43 / 973.21` | `1.01 / 48.63 / 93.37` | `0.9793` | CPU-bound (Argon2) |
| Default `300/min` proof (spoofed XFF) | `~16.7` | `330` reqs | `300` `302` / `30` `429` | — | — | `1.0000` | **Met** (`Retry-After: 27–28`, key `rl:redirect:172.30.0.1:*` only) |

Note on `mixed_workload.js`: an earlier 2m run where `.local` failed email validation (`login ok: 0%` fast `422`) had `0` drops and redirect client `3.04 / 4.17 / 9.28 ms` (server `0.52 / 0.99 / 2.19 ms`). Once `@loadtest.example.com` exercised real Argon2 hashing (`~3 logins/s`), CPU contention under `1.5` CPU/replica pushed server p99 to `93.37 ms`.

**Isolated capacity probe (`cpus: 1.5`, `2` workers per replica, `5,000` warmed codes):**

| Replicas | Clean Max RPS (`0` drops) | Server p50 / p95 / p99 (ms) | Saturation Point | Scaling vs 1 Replica |
|----------|---------------------------|-----------------------------|------------------|----------------------|
| `1` | `500` | `0.62 / 3.46 / 7.05` | `600` (`582.91` deliv., `207` drops) | `1.00×` |
| `2` | `800` | `0.62 / 9.97 / 40.63` | `1,000` (`955.46` deliv., `645` drops) | `1.64×` |
| `3` | `1,000` | `0.72 / 7.08 / 55.04` | `1,200` (`1,180.72` deliv., `273` drops) | `2.02×` |

At `1,200 rps` on 3 replicas, all `app` containers pinned their CFS quota (`155.2% / 158.1% / 156.7%`) while Nginx (`31.8%`), Redis (`38.9%`), Postgres (`79.0%`), and workers (`55.6% / 56.2%`) retained headroom. Sizing formula `ceil(5000 / (rps_per_replica * 0.7))` gives **`ceil(5000 / (500 * 0.7)) = 15` app replicas** (`cpus: "1.5"`, `2` workers each) based on the isolated 1-replica rate on this battery-powered host (`22` using the host-contended 3-replica `333 rps/replica` figure).

**Failure drills (`3` replicas, `500 rps` constant-arrival-rate):**

| Drill | Requests | Unexpected Error Rate | Dropped Iterations | Client p50 / p95 / p99 (ms) | Recovery & Notes |
|-------|----------|-----------------------|--------------------|-----------------------------|------------------|
| Kill `app-2` (`40s`) | `20,000` | `0.00%` (`0`) | `0` | `2.98 / 4.95 / 8.51` | Instant Nginx failover (peak `32.2 ms` p99 during kill second); `app-2` recreated in `1.21 s` |
| Stop `worker-1` (`15s`) | `20,001` | `0.00%` (`0`) | `0` | `3.06 / 4.90 / 6.88` | `worker-2` absorbed load (`pending=4, lag=2` mid-outage → `0/0` post-restart) |
| Stop `redis` (`15s`) | `18,730` | `0.00%` (`0`) | `3,771` | `3.38 / 2,967.39 / 3,790.07` | Postgres fallback served every redirect; p99 returned to `4.1 ms` `~5 s` after `docker start`; `analytics_workers` intact (`lag=0`) |
| Restart `postgres` (`40s`) | `20,001` | `0.045%` (`9` × `503`) | `0` | `3.07 / 4.56 / 6.98` | All `9` `503`s were unknown-code misses in a `0.86 s` window (`t+0.09s..+0.95s`); `19,574/19,574` warm hits stayed `302` |
| `FLUSHALL` Redis (`45s`) | `22,501` | `0.00%` (`0`) | `0` | `3.04 / 6.56 / 7.97` | Hit ratio `97.78% → 83.12% → 92.40%`. Workers logged `ResponseError` (`NOGROUP`) until restarted, then recreated group and drained `17,635` events (`lag=0`) in `≤ 5 s` |

## 10. Scaling roadmap (beyond MVP)

1. Multiple app replicas + Nginx/ALB.
2. Redis replica/Sentinel or managed Redis; CDN or edge caching for hot redirects.
3. Postgres read replica, then partitioning/sharding.
4. Move analytics to a column store (ClickHouse/BigQuery) if volume demands.
5. Key Generation Service for code allocation.
