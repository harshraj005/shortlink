# Product Requirements Document — ShortLink

Version 1.0 (MVP) · Status: Draft

## 1. Overview

**What it does:** ShortLink turns long URLs into short, unique links (e.g. `https://sho.rt/aB3xK9Q`). Visiting a short link redirects the visitor to the original URL. Registered users can choose custom aliases, set expiry, disable or delete links, and see basic click analytics.

**Who it's for:**
- *Link creators* (marketers, creators, developers): sign in, create and manage links, view stats.
- *Visitors*: click a short link and get redirected fast. No account needed.

**Problem solved:** Long URLs are hard to share and track. Users want short, reliable, controllable links with basic analytics.

**Out of scope for v1 (nice-to-haves):** QR codes, teams/workspaces, custom domains, A/B or geo-routing, paid plans, OAuth/social login, public API keys, browser extension, anonymous link creation.

## 2. User flows

1. **Register / Login:** email + password → session cookie → dashboard.
2. **Create link:** paste long URL, optionally set a custom alias and an expiry, submit and get the short URL with a copy button.
3. **Visit link:** `GET /{code}` → `302` to the original URL. Expired or disabled links show a friendly 410 page; unknown codes show a 404 page.
4. **Manage links:** dashboard table with search, status, clicks, and actions (copy, disable/enable, edit expiry, delete).
5. **View analytics:** per-link page with total clicks, clicks over time (last 7/30 days), and a recent-access list.

## 3. Functional requirements

| ID | Requirement | Priority |
|----|-------------|----------|
| F1 | Submit a long URL, receive a unique 7-char short code | Must |
| F2 | Redirect short URL to original URL | Must |
| F3 | Custom alias (3–32 chars, `[A-Za-z0-9_-]`), rejected if taken or reserved | Must |
| F4 | Optional expiration (`expires_at`); expired links return 410 | Must |
| F5 | Disable/enable and soft-delete own links | Must |
| F6 | Click count + access timestamp per click | Must |
| F7 | Register/login/logout; links owned by user | Must |
| F8 | Per-user dashboard (list, search, paginate) | Must |
| F9 | Per-link analytics page (clicks over time, recent clicks) | Should |
| F10 | Abuse protection: URL validation, blocklist, rate limiting | Must |

## 4. Non-functional requirements and targets

| Area | Target |
|------|--------|
| Latency | Redirect p99 < 50 ms server-side on a cache hit; < 150 ms on a miss |
| Scale | 1M new URLs/day, 100M redirects/day, ~5K redirects/sec peak |
| Availability | 99.9%+ for redirects; analytics failure must never break redirects |
| Reliability | A code always maps to the same URL; the unique constraint is enforced in the DB |
| Uniqueness | DB unique index on `code`; retry on collision |
| Security | Validate URLs, block private/internal targets, hash passwords, rate-limit, no secrets in code |

## 5. Technology per function

| Function | Technology | Purpose |
|----------|-----------|---------|
| API + redirect service | **FastAPI** (async), Uvicorn | High-throughput async HTTP, auto OpenAPI docs |
| Validation/config | **Pydantic v2**, pydantic-settings | Request validation, typed env config |
| Primary datastore | **PostgreSQL 16** | Durable source of truth; unique constraint on `code` |
| ORM / migrations | **SQLAlchemy 2.0 (async)**, asyncpg, **Alembic** | Models and versioned schema |
| Cache | **Redis 7** | `code → long_url` cache for sub-ms redirects; rate-limit counters |
| Analytics pipeline | Redis Stream/list + background worker | Click recording off the redirect hot path |
| Auth | argon2 (passlib/argon2-cffi), signed session cookie (JWT, httpOnly) | Secure login without third parties |
| Web UI | **Jinja2 templates + HTMX + Tailwind (CDN)** | Server-rendered UI, no separate frontend build |
| Rate limiting | Redis-based sliding/fixed window (custom dependency or slowapi) | Protect create/login/redirect endpoints |
| Malicious link defense | URL scheme/host validation, blocklist, optional Google Safe Browsing | Reduce phishing/malware abuse |
| Containers | **Docker Compose** | Reproducible Postgres + Redis + app |
| Testing | pytest, pytest-asyncio, httpx, testcontainers or compose DB | Unit and integration tests |
| Lint/format | ruff, mypy (optional) | Code quality |
| CI (later) | GitHub Actions | Run tests/lint on every PR |

## 6. Data model (summary)

Full schema is in `ARCHITECTURE.md`. Tables: `users`, `urls`, `click_events`.

## 7. Success criteria for the MVP

- All "Must" requirements pass automated tests (`126 passed`, `87.54%` branch coverage on `app/services`, zero `# pragma: no cover`).
- Load test on a laptop/dev box sustains ≥ 1,000 redirects/sec with cache warm and p95 < 50 ms.
  - **Measured** (`AMD Ryzen 5 5625U`, 6 cores / 12 threads, `14 GiB` RAM, Linux `7.0.0-38-generic`, Docker `29.10.0`, 4 Uvicorn workers, Locust `--processes 4`, Zipf `s=1.2` over 2,000 warmed codes + 2% unknown):
    - **Warm peak (`u=80`, 20s, 1-RTT Lua):** `2,330.99` `GET /{code}` rps (`2,378.96` agg), p50 `30 ms`, p95 `44 ms`, p99 `69 ms`, `0.00%` failures — **meets ≥ 1,000 rps and p95 < 50 ms** (p99 exceeds the `50 ms` stretch target in §4).
    - **Fixed-rate (`u=120`, `LOADTEST_PER_USER_RPS=10`, 30s):** `1,151.61` `GET /{code}` rps (`1,177.56` agg, `1,199.50` steady-state), p50 `18 ms`, p95 `47 ms`, p99 `90 ms`, `0.00%` failures; `34,620 / 34,620` clicks reconciled.
    - **Saturation spike (`u=200`, 15s, unbounded):** `1,824.78` `GET /{code}` rps (`1,860.54` agg), p50 `97 ms`, p95 `150 ms`, p99 `180 ms` (`230 ms` agg), `0.00%` failures — p99 degrades under saturation, and the `5,000 rps` peak design target requires horizontal scaling beyond this single dev laptop.
    - Full `10-min` fixed-rate and `30–60-min` soak runs have **not** been executed yet.
- Killing Redis does not break redirects (falls back to Postgres; verified live: `5,439` reqs, `0.00%` failures). Stopping Postgres returns `503` + `Retry-After: 2` on cache misses (verified live for JSON and HTML after adding `socket.gaierror` handling).
- No secrets in git history; `.env` ignored.

## 8. Project milestones (summary)

Detailed tasks, acceptance criteria, and agent prompts are in `MILESTONES.md`.

| Milestone | Outcome |
|-----------|---------|
| M0 | Repo, Docker Compose, FastAPI skeleton, `/health` |
| M1 | DB models + Alembic migrations |
| M2 | Create + redirect (Postgres only) |
| M3 | Redis cache, expiry/disable semantics |
| M4 | Auth (register/login/logout) |
| M5 | Link management API (custom alias, disable, delete, list) |
| M6 | Click analytics pipeline |
| M7 | Security + rate limiting |
| M8 | Web UI (landing, auth, dashboard, analytics) |
| M9 | Tests, load test, hardening, docs |

## 9. Assumptions and open questions

- Link creation requires login in v1 (simpler abuse control). Anonymous creation can come later.
- Redirect status is **302** (not 301) so every click reaches the server and can be counted.
- Soft delete is used. Deleted codes are not reused, to avoid hijacking old links.
- Base URL for short links comes from the `BASE_URL` env var.
