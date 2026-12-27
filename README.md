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
| `REDIRECT_RATE_LIMIT_PER_MIN` | `300` | Per-IP redirect rate limit per minute (override only via `docker-compose.loadtest.yml`) |
| `UVICORN_WORKERS` | `4` | Number of Uvicorn worker processes in the `app` container |
| `DB_POOL_SIZE` | `8` | SQLAlchemy persistent pool size per `app` worker |
| `DB_MAX_OVERFLOW` | `8` | SQLAlchemy burst overflow per `app` worker |
| `WORKER_DB_POOL_SIZE` | `4` | SQLAlchemy persistent pool size for `worker` |
| `WORKER_DB_MAX_OVERFLOW` | `4` | SQLAlchemy burst overflow for `worker` |
| `REDIS_MAX_CONNECTIONS` | `100` | Redis connection pool cap per `app` worker |
| `WORKER_REDIS_MAX_CONNECTIONS` | `20` | Redis connection pool cap for `worker` |

## Connection pool sizing

- **PostgreSQL** (default `max_connections = 100`):
  `UVICORN_WORKERS × (DB_POOL_SIZE + DB_MAX_OVERFLOW) + (WORKER_DB_POOL_SIZE + WORKER_DB_MAX_OVERFLOW) = 4 × (8 + 8) + (4 + 4) = 72 < 100` (leaves `28` connections headroom for migrations, health checks, and admin sessions).
- **Redis** (default `maxclients = 10000`):
  `4 × 100 + 20 = 420 << 10000`.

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

- Automated tests isolate Postgres in `shortlink_test` and Redis in DB `/1` (`FLUSHDB` only, guarded by `pytest.exit` if misconfigured), and assert every non-stream Redis key has a positive TTL while `clicks` does not.
- Current branch coverage on `app/services`: **87.54%** (`126 passed`, zero `# pragma: no cover`).

## Security verification (`TRUSTED_PROXY_IPS`)

Tested live against the running `app` container with `-H "X-Forwarded-For: 203.0.113.77"`:

| `TRUSTED_PROXY_IPS` | Status | Redis rate-limit key written | Outcome |
|---------------------|--------|------------------------------|---------|
| `""` (empty/unset, default) | `302` | `rl:redirect:172.19.0.1:29973323` | Spoofed `X-Forwarded-For` ignored; direct peer IP used |
| `"172.16.0.0/12"` | `302` | `rl:redirect:203.0.113.77:29973324` | Trusted proxy header honored |

## Load test results

### Test environment

- **Hardware:** AMD Ryzen 5 5625U (6 cores / 12 threads), 14 GiB RAM, Linux 7.0.0-38-generic
- **Docker:** Engine 29.10.0, 12 CPUs / ~14.5 GiB available (Redis currently configured with `--maxmemory 512mb --maxmemory-policy volatile-lru`; no CPU/RAM cap on `app`/`worker`/`postgres`)
- **Workload:** Locust 2.48.0 (`--headless --processes 4`), Zipf distribution (`s=1.2`) over `2,000` pre-warmed short codes + `2%` random unknown codes (`404` negative-cache path), using `docker-compose.loadtest.yml` (**synthetic single-IP benchmarks only — never use in production**). Follow-up runs isolate data under disabled user `loadtest@shortlink.local` with prefix `lt_0000`–`lt_1999` (cleaned afterwards with `python -m loadtest.cleanup`).

### Results

| Run | Redis RTTs / hit | `GET /{code}` req/s | Aggregated req/s | `GET /{code}` p50 | `GET /{code}` p95 | `GET /{code}` p99 | Agg p99 | Failures |
|-----|------------------|---------------------|------------------|-------------------|-------------------|-------------------|---------|----------|
| 20s warm (`u=80`, separate calls, Redis `256mb allkeys-lru`) | 3 | 1,981.56 | 2,022.36 | 38 ms | 50 ms | 62 ms | — | 0.00% |
| 20s warm (`u=80`, Lua hot path, Redis `256mb allkeys-lru`) | **1** | **2,330.99** | **2,378.96** | **30 ms** | **44 ms** | 69 ms | — | **0.00%** |
| 30s fixed-rate (`u=120`, `LOADTEST_PER_USER_RPS=10`, `512mb volatile-lru`) | **1** | 1,151.61 | 1,177.56 *(1,199.50 steady)* | **18 ms** | **47 ms** | 90 ms | 91 ms | **0.00%** |
| 15s saturation spike (`u=200`, unbounded, `512mb volatile-lru`) | **1** | 1,824.78 | 1,860.54 | 97 ms | 150 ms | **180 ms** | **230 ms** | **0.00%** |

- **p99 under saturation (honest result):** On this single 6C/12T laptop with 4 Uvicorn workers, throughput peaks near `u=80` (`2,331` `GET /{code}` rps, p99 `69 ms`). Pushing concurrency to `u=200` saturates the stack, dropping throughput to `1,861` agg rps and raising p99 to `180 ms` (`GET /{code}`) / `230 ms` (aggregated). Even at `~1,200 rps` fixed-rate, Locust's `constant_throughput(10)` pacing introduces periodic bursts that push p99 to `90 ms` (while p50 stays `18 ms` and p95 stays `47 ms`). The `5,000 rps` peak design target exceeds what this single dev machine can sustain and requires horizontal scaling.
- **Not yet executed:** The full **10-minute fixed-rate (~1,200 rps)** run and **30–60-minute soak** run have not been executed yet; the reproducible profile is ready in [`loadtest/README.md`](loadtest/README.md) (`LOADTEST_PER_USER_RPS=10`).
- **Optimizations made:**
  1. Replaced Starlette `BaseHTTPMiddleware` with pure ASGI middleware (`SecurityHeadersAndCsrfMiddleware`) and disabled duplicate Uvicorn access logs (`--no-access-log`); successful `302` redirects are not logged at `INFO`.
  2. Configured 4 Uvicorn worker processes with bounded SQLAlchemy/Redis pools matching the `max_connections` invariant.
  3. Combined redirect rate limiting (`INCR` + `EXPIRE`), cache lookup (`url:{code}` with precedence over `miss:{code}`), and conditional `XADD clicks` (for active links without expiry) into one atomic Lua script, cutting Redis round trips from **3 → 1** (`+17.6%` throughput, `-21%` p50, `-12%` p95).
- **Post-run analytics reconciliation & resource snapshot:**
  - 20s 1-RTT Lua run: Locust `302` = `46,747` · Postgres `click_count` delta = **`46,747`** (`match: true`), `pending = 0`, `lag = 0`, `drain_seconds = 0.0`, hit ratio **`92.50%`** (up from `49.19%` when `MGET` queried `miss:{code}` on every hit).
  - 30s fixed-rate run: Locust `302` = `34,620` · Postgres `click_count` delta = **`34,620`** (`match: true`), `pending = 0`, `lag = 0`, `drain_seconds = 0.0`, hit ratio **`92.57%`**, Redis `used_memory_human = 7.15M`, Postgres active connections = `15`.
  - 15s saturation spike: Locust `302` = `27,556` · Postgres `click_count` delta = `27,563` (`+7` in-flight requests finishing during shutdown), `pending = 0`, `lag = 0`, `drain_seconds = 0.0`, cumulative `stream_xlen = 62,183` (`34,620 + 27,563`), Redis `used_memory_human = 11.01M`, Postgres active connections = `19`.
- **Redis eviction policy & stream buffer (`MAXLEN ~ 1,000,000`):**
  - `docker-compose.yml` configures `--maxmemory 512mb --maxmemory-policy volatile-lru`. Every non-stream key (`url:{code}`, `miss:{code}`, `rl:*`) sets a positive TTL so Redis LRU-evicts cache/rate-limit keys under pressure; the `clicks` stream has **no TTL** so unprocessed click events are not evicted.
  - Measured payload overhead is **`~148 bytes/event`** (`46,747` entries used `6.60 MiB`), so `MAXLEN ~ 1,000,000` buffers **`~141 MiB`**:
    - At `1,200 rps`: **~13.9 minutes** of unprocessed clicks.
    - At `2,331 rps`: **~7.1 minutes** of unprocessed clicks.
    - At `5,000 rps`: **~3.3 minutes** of unprocessed clicks.
  - In production, isolate the `clicks` stream on a dedicated Redis instance with `noeviction`.

### Failure drills (under load)

| Drill | Workload | Result | Recovery |
|-------|----------|--------|----------|
| Stop `redis` mid-run | Locust 2 procs, 20 users, 8s | `5,439` reqs, **`0.00%` failures**, degraded to Postgres fallback (`675 req/s`, p50 `24 ms`, p95 `62 ms`, max `557 ms` at cutover due to `0.5s` Redis timeout) | `docker compose start redis` → `/health` returned `ok` immediately |
| Stop `worker` during load | Locust 2 procs, 40 users, 8s | `19,976` reqs, **`0.00%` failures**, `2,479.79 req/s`, p50 `12 ms`, p95 `19 ms`, backlog queued (`lag = 19,574`, `pending = 0`) | `docker compose start worker` → drained all `19,574` events in **`9.33 s`** (`~2,098 events/s` incl. startup) to `lag = 0, pending = 0` |
| Restart `postgres` mid-run *(prior to `503` handler)* | Locust 2 procs, 40 users, 8s | `16,492` reqs (`2,047.46 req/s`, p50 `15 ms`, p95 `26 ms`). Warm `GET /{code}`: `16,122 / 16,134` succeeded (`0` HTTP 500s; `12` socket resets during container restart). Cold `GET /{unknown}`: `63` HTTP `500` + `2` resets during the ~1.5s DB outage | Recovered automatically with **no `app` restart**; `/health` returned `ok` |
| Stop `postgres` *(after `503` handler + `socket.gaierror`)* | Targeted `curl` (JSON + `Accept: text/html`) on cold misses | Both returned **`503 Service Unavailable`** with **`Retry-After: 2`** (JSON `SERVICE_UNAVAILABLE` and HTML `errors/503.html`), zero `500`s | `docker compose start postgres` → `/health` returned `ok` |

## Documentation

- [PRD](docs/PRD.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Wireframes](docs/WIREFRAMES.md)
- [Milestones](docs/MILESTONES.md)
- [Setup Guide](docs/SETUP.md)
- [Review & Testing Guide](docs/REVIEW_AND_TESTING.md)
- [Load Test Guide](loadtest/README.md)
