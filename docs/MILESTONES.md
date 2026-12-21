# Build Plan — Milestones and Agent Prompts

**How to use:** One milestone per agent session/conversation. Paste the prompt, let the agent plan, review the plan *before* it codes (use Antigravity's Planning mode), then review the diff, run tests, and commit. Do not move on until acceptance criteria pass.

Every prompt implicitly includes: *"Follow `.agent/rules/global-rules.md`. Read `docs/PRD.md` and `docs/ARCHITECTURE.md` first. Only do this milestone."*

Target folder structure (created progressively):

```
app/
├── main.py
├── core/        (config.py, security.py, rate_limit.py, logging.py)
├── db/          (session.py, base.py, models/)
├── schemas/
├── api/         (deps.py, v1/auth.py, v1/urls.py)
├── services/    (url_service.py, code_generator.py, cache.py, analytics.py, url_validator.py)
├── web/         (routes.py, templates/, static/)
├── redirect.py  (public GET /{code} router, registered LAST)
└── worker/      (analytics_worker.py)
alembic/
tests/
```

---

## M0 — Repo and scaffolding

**Goal:** Running FastAPI skeleton with Postgres and Redis in Docker.

**Deliverables:** `pyproject.toml` (or `requirements.txt`), `app/main.py`, `app/core/config.py` (pydantic-settings reading `.env`), `Dockerfile`, app service added to `docker-compose.yml`, `GET /health` checking DB and Redis, ruff config, pytest config, one passing test.

**Acceptance:** `docker compose up -d` starts everything; `curl localhost:8000/health` returns `{"status":"ok","db":"ok","redis":"ok"}`; `pytest` and `ruff check` pass.

**Prompt:**
```
Read .agent/rules/global-rules.md, docs/PRD.md and docs/ARCHITECTURE.md.
Implement Milestone M0 only. Scaffold a Python 3.12 FastAPI project using the
folder structure in docs/MILESTONES.md. Use pydantic-settings to load config from
.env (see .env.example). Add a Dockerfile and an `app` service to the existing
docker-compose.yml. Implement GET /health that checks Postgres and Redis.
Add ruff + pytest config and one test for /health. First show me a short plan;
do not start coding until I approve. Do not implement any other feature.
```

---

## M1 — Database models and migrations

**Goal:** Schema from `ARCHITECTURE.md` as SQLAlchemy 2.0 async models and an Alembic migration.

**Deliverables:** models for `User`, `Url`, `ClickEvent`; async session factory; Alembic configured for async; initial migration creating tables, indexes, `citext` extension; `make`/script commands to migrate.

**Acceptance:** `alembic upgrade head` on a fresh DB creates all tables and indexes; `alembic downgrade base` works; model test inserts a URL and a duplicate `code` raises an integrity error.

**Prompt:**
```
Implement Milestone M1 only. Create SQLAlchemy 2.0 async models for users, urls and
click_events exactly matching the schema in docs/ARCHITECTURE.md section 5 (including
the CHECK constraint, unique index on code, and both indexes). Configure Alembic for
async and generate the initial migration (include CREATE EXTENSION citext).
Write tests proving a duplicate code violates the unique constraint. Show the plan first.
```

---

## M2 — Create and redirect (Postgres only)

**Goal:** Core product loop without cache.

**Deliverables:** `code_generator.py` (random Base62, 7 chars, `secrets` module), `url_validator.py` (scheme, length, no credentials, reject private hosts), `url_service.create_url()` with retry on `IntegrityError` (max 5), `POST /api/v1/urls` (temporarily unauthenticated, marked TODO until M4), public `GET /{code}` → 302, 404 for unknown, 410 for expired/disabled/deleted.

**Acceptance:** create → returns short URL; visiting it returns 302 with correct `Location`; expired link returns 410; invalid/private URLs return 422; test simulating collisions proves retry logic.

**Prompt:**
```
Implement Milestone M2 only. Add Base62 7-char code generation using the `secrets`
module, URL validation (http/https only, max 2048 chars, no embedded credentials,
reject localhost/private/loopback/link-local hosts), POST /api/v1/urls and the public
redirect GET /{code} returning 302 (404 unknown, 410 expired/disabled/deleted).
Retry up to 5 times on unique-violation. Register the redirect router LAST so it does
not shadow other routes, and add the reserved alias list from ARCHITECTURE.md section 7.
Skip auth for now (leave a clear TODO). Write tests for success, expiry, 404, 410,
invalid URLs, and collision retry. Show the plan first.
```

---

## M3 — Redis cache

**Goal:** Fast redirects and correct invalidation.

**Deliverables:** `cache.py` with `get_url(code)`, `set_url(...)`, `invalidate(code)`, negative caching (60 s); redirect uses cache → DB fallback; TTL = min(24h, time to expiry); graceful fallback if Redis is unavailable (log and continue).

**Acceptance:** second redirect for same code hits cache (verify via test/metric); stopping Redis container doesn't break redirects; disabling a link takes effect immediately (cache invalidated).

**Prompt:**
```
Implement Milestone M3 only. Add Redis caching for the redirect path following
ARCHITECTURE.md section 6: key url:{code} storing JSON {id,long_url,status,expires_at},
TTL capped at link expiry, 60s negative cache (miss:{code}). Redis errors must be
caught, logged, and must fall back to Postgres, never failing a redirect. Provide
cache.invalidate(code) to be called by every mutation later. Add tests: cache hit,
miss then populate, negative cache, Redis-down fallback, expiry respected from cache.
Show the plan first.
```

---

## M4 — Authentication

**Goal:** Register, login, logout, protected endpoints.

**Deliverables:** argon2 password hashing, JWT in httpOnly/SameSite=Lax cookie (Secure when `ENV=production`), `get_current_user` dependency, endpoints under `/api/v1/auth`, `POST /api/v1/urls` now requires auth and sets `user_id`.

**Acceptance:** duplicate email → 409; wrong password → 401 with generic message; protected endpoint without cookie → 401; passwords never logged or returned.

**Prompt:**
```
Implement Milestone M4 only. Add register/login/logout/me endpoints under /api/v1/auth.
Hash passwords with argon2. Issue a signed JWT in an httpOnly, SameSite=Lax cookie
(Secure flag controlled by settings), secret from SECRET_KEY in .env. Add a
get_current_user dependency and require auth on POST /api/v1/urls, storing user_id.
Use identical error messages for unknown email vs wrong password. Add tests for all
paths. Review that no secret or password hash is ever logged or returned. Plan first.
```

---

## M5 — Link management API

**Goal:** Custom alias, list, details, disable/enable, delete, expiry edit.

**Deliverables:** `custom_alias` on create (validate `^[A-Za-z0-9_-]{3,32}$`, not reserved, 409 if taken); `GET /urls` with pagination, search, status filter; `GET/PATCH/DELETE /urls/{code}`; ownership checks (404 for other users' links); soft delete; cache invalidation on every mutation.

**Acceptance:** user A cannot read or modify user B's link; deleted code stays reserved (not reusable); disabled link returns 410 immediately; alias conflict returns 409.

**Prompt:**
```
Implement Milestone M5 only. Add custom alias support, list (pagination, q search,
status filter), get, patch (status, expires_at) and soft delete for URLs. Enforce
ownership on every endpoint (return 404 for other users' links). Call
cache.invalidate(code) after every mutation. Deleted codes must never be reusable.
Write tests including cross-user access attempts, alias conflicts, reserved aliases,
and immediate effect of disable on the redirect. Plan first.
```

---

## M6 — Analytics pipeline

**Goal:** Click tracking off the hot path.

**Deliverables:** on redirect, `XADD clicks` (non-blocking, errors swallowed); `analytics_worker.py` consuming via consumer group in batches (500 events / 2 s), bulk insert to `click_events`, grouped `click_count` and `last_accessed_at` updates; `GET /urls/{code}/analytics?days=`; worker service in Docker Compose; `ip_hash` = salted hash using `IP_HASH_SALT`.

**Acceptance:** N redirects → `click_count == N` after the worker flushes; killing the worker loses no events (they're re-consumed); redirect latency unaffected when the worker is stopped; no raw IPs stored.

**Prompt:**
```
Implement Milestone M6 only. On each successful redirect, push a click event
(url_id, timestamp, referrer, user_agent, salted ip_hash) to a Redis Stream without
blocking or failing the redirect. Build a separate worker (app/worker/analytics_worker.py)
using a consumer group that batches events and bulk-inserts into click_events and
updates click_count/last_accessed_at per URL. Add the worker to docker-compose.yml.
Add GET /api/v1/urls/{code}/analytics?days=7|30 returning totals, a per-day series and
the last 20 clicks (owner only). Tests: counts match, worker restart safe, Redis stream
failure does not break redirects. Plan first.
```

---

## M7 — Security and rate limiting

**Goal:** Abuse protection.

**Deliverables:** Redis-based rate limiter dependency (create 30/h/user, login 5/min/IP+email, redirect 300/min/IP) returning 429 with `Retry-After`; domain blocklist file `app/core/blocklist.txt`; DNS-resolution check against private ranges at create time; optional Google Safe Browsing check (skipped if `SAFE_BROWSING_API_KEY` empty); block self-referencing URLs; security headers middleware; CSRF protection for form posts.

**Acceptance:** limits trigger correctly in tests; blocklisted and private-IP targets rejected; a URL pointing to your own domain is rejected.

**Prompt:**
```
Implement Milestone M7 only. Add a reusable Redis rate-limit dependency with the limits
in ARCHITECTURE.md section 8 (429 + Retry-After). Add a domain blocklist, resolve hostnames
at create time and reject private/loopback/link-local IPs, reject URLs pointing at
BASE_URL's own host, and add an optional Google Safe Browsing check that is skipped when
SAFE_BROWSING_API_KEY is empty. Add security headers middleware. Do not hardcode any
key. Tests for every rejection path and each rate limit. Plan first.
```

---

## M8 — Web UI

**Goal:** Pages from `WIREFRAMES.md`.

**Deliverables:** Jinja2 templates + HTMX + Tailwind CDN: landing, login, register, dashboard (create form, links table, search/filter/pagination, inline enable/disable/delete), link analytics page with a simple bar chart, 404/410/429 pages. CSRF tokens on forms. UI calls the same service layer as the API.

**Acceptance:** full flow works in a browser: register → create → copy → visit → see clicks; layout works at 375 px width; no inline secrets; keyboard accessible.

**Prompt:**
```
Implement Milestone M8 only. Build the web UI described in docs/WIREFRAMES.md with
Jinja2 templates, HTMX and Tailwind via CDN: landing, register, login, dashboard and link
analytics pages, plus 404/410/429 error pages. Reuse the existing service layer (do not
duplicate business logic in route handlers). Add CSRF protection to forms, inline
validation errors, and empty states. Keep it responsive down to 375px. Add a few
route-level tests (pages render, auth redirect works). Plan first.
```

---

## M9 — Testing, load test, hardening, docs

**Goal:** Prove it meets the NFRs.

**Deliverables:** coverage report (target ≥ 80% on services), Locust or k6 script for redirects (`loadtest/`), results table in README, structured JSON logging, `/metrics` (optional Prometheus), GitHub Actions workflow (ruff + pytest with Postgres/Redis services), updated README with run instructions.

**Acceptance:** ≥ 1,000 redirects/sec locally with cache warm, p95 < 50 ms; CI green; fresh clone can run the app using only README steps.

**Prompt:**
```
Implement Milestone M9 only. Add a Locust (or k6) load test for GET /{code} with a
warm cache and report requests/sec and p50/p95/p99 in the README. Add structured JSON
logging, a GitHub Actions workflow running ruff and pytest against Postgres and Redis
service containers, and a coverage report. Fix any bottlenecks found (connection pool
sizing, number of Uvicorn workers) and explain each change. Update the README so a
fresh clone can run the whole system. Plan first.
```

---

## Stretch ideas (after v1 ships)

Anonymous creation with strict limits, QR codes, link click rollups table, custom domains, bulk import, admin abuse dashboard, API keys, OAuth login.
