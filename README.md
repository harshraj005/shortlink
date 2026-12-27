# ShortLink — URL Shortener

A scalable URL shortener built with **FastAPI + PostgreSQL 16 + Redis 7**, featuring a server-rendered **Jinja2 + HTMX + Tailwind** web UI, Argon2/JWT authentication, link management, async click analytics, rate limiting, and hardened Docker deployment.

## Features

- Random 7-character Base62 short codes (`secrets`) and custom aliases (`[A-Za-z0-9_-]{3,32}`) with DB uniqueness enforcement and collision retry.
- Fast `302` redirects backed by Redis (`url:{code}`, 60s `miss:{code}` negative cache, single-round-trip Lua hot path combining rate limit + cache lookup + conditional click `XADD`) with graceful Postgres fallback.
- Authentication with Argon2id password hashing, HS256 JWT in `HttpOnly`, `SameSite=Lax` cookie (`Secure` in production), and `Authorization: Bearer` API support.
- Per-user link management (`GET/POST /api/v1/urls`, `GET/PATCH/DELETE /api/v1/urls/{code}`), soft deletes (codes permanently reserved), and immediate Redis invalidation on mutations.
- Off-path click analytics via Redis Stream (`clicks`) and background worker (`analytics_workers` consumer group with `XAUTOCLAIM` crash recovery, commit-then-`XACK` at-least-once delivery, salted HMAC-SHA256 `ip_hash`).
- Abuse protection: Redis fixed-window rate limits, domain blocklist, async DNS validation against private/loopback/link-local ranges, self-URL blocking, optional Google Safe Browsing API check, security headers, strict API/UI CSP, and HMAC-signed session-bound CSRF protection.
- Web UI (`/`, `/register`, `/login`, `/dashboard`, `/dashboard/links/{code}`) with pinned HTMX + SRI, inline SVG charts, and `404`/`410`/`429` error pages.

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

- Automated tests isolate Postgres in `shortlink_test` and Redis in DB `/1` (`FLUSHDB` only, guarded by `pytest.exit` if misconfigured).
- Current branch coverage on `app/services`: **87.54%** (`123 passed`, zero `# pragma: no cover`).

## Load test results

### Test environment

- **Hardware:** AMD Ryzen 5 5625U (6 cores / 12 threads), 14 GiB RAM, Linux 7.0.0-38-generic
- **Docker:** Engine 29.10.0, 12 CPUs / ~14.5 GiB available (Redis capped at `--maxmemory 256mb --maxmemory-policy allkeys-lru`; no CPU/RAM cap on `app`/`worker`/`postgres`)
- **Workload:** Locust 2.48.0 (`--headless --processes 4 -u 80 -r 20 -t 20s`), Zipf distribution (`s=1.2`) over `2,000` pre-warmed short codes (`lt0000`–`lt1999`) + `2%` random unknown codes (`404` negative-cache path), using `docker-compose.loadtest.yml` to lift `REDIRECT_RATE_LIMIT_PER_MIN` only for this single-IP synthetic run.

### Results (Before vs After hot-path optimization)

| Variant | Redis RTTs / cache hit | `GET /{code}` req/s | Aggregated req/s | `GET /{code}` p50 | `GET /{code}` p95 | `GET /{code}` p99 | Failures |
|---------|------------------------|---------------------|------------------|-------------------|-------------------|-------------------|----------|
| 4 workers, pure ASGI middleware, separate calls (`EVAL` + `MGET` + `XADD`) | 3 | 1,981.56 | 2,022.36 | 38 ms | 50 ms | 62 ms | 0.00% |
| 4 workers, pure ASGI middleware, atomic Lua hot path (`app/services/redirect_hot_path.py`) | **1** | **2,330.99** | **2,378.96** | **30 ms** | **44 ms** | 69 ms | **0.00%** |

- **Optimizations made:**
  1. Replaced Starlette `BaseHTTPMiddleware` with pure ASGI middleware (`SecurityHeadersAndCsrfMiddleware`) and disabled duplicate Uvicorn access logs (`--no-access-log`); successful `302` redirects are not logged at `INFO`.
  2. Configured 4 Uvicorn worker processes with bounded SQLAlchemy/Redis pools matching the `max_connections` invariant.
  3. Combined redirect rate limiting (`INCR` + `EXPIRE`), cache lookup (`url:{code}` with precedence over `miss:{code}`), and conditional `XADD clicks` (for active links without expiry) into one atomic Lua script, cutting Redis round trips from **3 → 1** (`+17.6%` throughput, `-21%` p50, `-12%` p95).
- **Post-run analytics reconciliation (1-RTT run):**
  - Locust `302` responses: `46,747` · Postgres `click_count` delta: **`46,747`** (`match: true`).
  - Worker kept up in real time (`pending = 0`, `lag = 0`, `drain_seconds = 0.0`).
  - Redis `INFO stats` keyspace hit ratio rose from `49.19%` (with `MGET` querying `miss:{code}` on every hit) to **`92.50%`** (Lua skips checking `miss:{code}` on `url:{code}` hits).
- **Stream memory / `MAXLEN ~ 1,000,000` check:**
  - `46,747` stream entries used `6.60 MiB` (`8.52M - 1.92M`) ≈ **`148 bytes/event`**.
  - At `2,331 req/s`, `MAXLEN ~ 1,000,000` buffers **~7.1 minutes** of unprocessed clicks (`~141 MiB`).
  - **Caveat:** With Redis capped at `256mb` and `allkeys-lru`, a full 1M-entry stream leaves `~115 MiB` for cached URLs and rate-limit keys. In production, isolate the `clicks` stream on a dedicated Redis instance with `noeviction` so LRU eviction cannot drop unprocessed events.

### Failure drills (under load)

| Drill | Workload | Result | Recovery |
|-------|----------|--------|----------|
| Stop `redis` mid-run | Locust 2 procs, 20 users, 8s | `5,439` reqs, **`0.00%` failures**, degraded to Postgres fallback (`675 req/s`, p50 `24 ms`, p95 `62 ms`, max `557 ms` at cutover due to `0.5s` Redis timeout) | `docker compose start redis` → `/health` returned `ok` immediately |
| Stop `worker` during load | Locust 2 procs, 40 users, 8s | `19,976` reqs, **`0.00%` failures**, `2,479.79 req/s`, p50 `12 ms`, p95 `19 ms`, backlog queued (`lag = 19,574`, `pending = 0`) | `docker compose start worker` → drained all `19,574` events in **`9.33 s`** (`~2,098 events/s` incl. startup) to `lag = 0, pending = 0` |
| Restart `postgres` mid-run | Locust 2 procs, 40 users, 8s | `16,492` reqs (`2,047.46 req/s`, p50 `15 ms`, p95 `26 ms`). Warm `GET /{code}`: `16,122 / 16,134` succeeded (`0` HTTP 500s; `12` socket resets during container restart). Cold `GET /{unknown}`: `63` HTTP `500` + `2` resets during the ~1.5s DB outage | Recovered automatically with **no `app` restart**; `/health` returned `ok` |

## Documentation

- [PRD](docs/PRD.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Wireframes](docs/WIREFRAMES.md)
- [Milestones](docs/MILESTONES.md)
- [Setup Guide](docs/SETUP.md)
- [Review & Testing Guide](docs/REVIEW_AND_TESTING.md)
- [Load Test Guide](loadtest/README.md)
