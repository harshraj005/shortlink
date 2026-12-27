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

**MVP deployment:** Docker Compose with `app`, `worker`, `postgres`, `redis`. The same design scales horizontally by adding app instances behind a load balancer.

## 3. Key flows

### Create short URL
1. Authenticate user, rate-limit, validate URL (scheme, length, host rules, blocklist).
2. If custom alias: validate format and reserved words, then insert (unique constraint decides availability).
3. Else generate a random 7-char Base62 code and insert. On unique violation, retry (max 5).
4. Return `short_url`. Optionally warm the cache.

### Redirect (hot path)
1. `GET /{code}` → look up `url:{code}` in Redis.
2. **Hit:** check status/expiry from the cached payload and redirect `302`.
3. **Miss:** query Postgres, populate Redis (TTL = min(24h, time-to-expiry)), redirect. Negative-cache unknown codes briefly (60 s) to stop scan abuse.
4. Push a click event to the Redis Stream (fire-and-forget). If Redis is down, skip analytics but still redirect.
5. Disabled/deleted/expired → **410**. Unknown → **404**.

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
);
CREATE INDEX idx_urls_user_created ON urls (user_id, created_at DESC);
CREATE INDEX idx_urls_expires ON urls (expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE click_events (
  id          BIGSERIAL PRIMARY KEY,
  url_id      BIGINT NOT NULL REFERENCES urls(id),
  clicked_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  referrer    TEXT,
  user_agent  TEXT,
  ip_hash     TEXT            -- salted hash, never raw IP
);
CREATE INDEX idx_clicks_url_time ON click_events (url_id, clicked_at DESC);
```

**Scaling notes:** partition `click_events` by month, drop or roll up old partitions into a daily aggregate table, and add read replicas for dashboard queries. If `urls` outgrows one node, shard by hash of `code`.

## 6. Redis key design

| Key | Value | TTL |
|-----|-------|-----|
| `url:{code}` | JSON `{long_url, status, expires_at, id}` | ≤ 24 h, capped at link expiry |
| `miss:{code}` | `1` (negative cache) | 60 s |
| `rl:{scope}:{identifier}:{window}` | counter | window length |
| `clicks` (Stream) | click event fields | trimmed (MAXLEN ~ 1M) |

Eviction policy: `allkeys-lru` with a memory limit.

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
- **Rate limits (Redis):** create 30/hour/user; login 5/min/IP+email; redirects 300/min/IP (generous); global per-IP cap at the proxy.
- **Auth:** argon2 hashing, httpOnly + Secure + SameSite=Lax cookie, CSRF token on UI forms, constant-time login failure messages.
- **Privacy:** store only a salted hash of the visitor IP.
- **Headers:** `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`, strict `Content-Security-Policy` on API responses (`default-src 'self'; frame-ancestors 'none'`) and UI pages (no `'unsafe-inline'` in `script-src`, pinned `htmx` with SRI).
- **Web UI CDN limitation (known production trade-off):** The MVP uses the Tailwind Play CDN for styling (`style-src 'self' 'unsafe-inline'`) and `unpkg.com` for pinned `htmx`. Before production launch, vendor `htmx` under `app/web/static/` and precompile Tailwind into a static CSS bundle so external CDNs and `'unsafe-inline'` styles can be removed from CSP.
- **Secrets:** env vars only; `.env` git-ignored.
- **Authorization:** every mutating endpoint checks `url.user_id == current_user.id`.

## 9. Availability and reliability

- Stateless app instances behind a load balancer; health checks on `/health`.
- Redis failure → fall back to Postgres (slower but correct). Analytics failure → drop events, never fail the redirect.
- Postgres: backups + PITR, then a streaming replica for failover and read scaling.
- Consumer groups (with `XAUTOCLAIM` recovery for dead consumers) and commit-then-`XACK` ordering provide at-least-once analytics delivery across worker restarts; a crash between Postgres `COMMIT` and Redis `XACK` may replay that batch and slightly overcount `click_count`.
- Cache invalidation on every mutation to keep "short URL → correct URL" invariant.

## 10. Scaling roadmap (beyond MVP)

1. Multiple app replicas + Nginx/ALB.
2. Redis replica/Sentinel or managed Redis; CDN or edge caching for hot redirects.
3. Postgres read replica, then partitioning/sharding.
4. Move analytics to a column store (ClickHouse/BigQuery) if volume demands.
5. Key Generation Service for code allocation.
