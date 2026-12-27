# Global Rules — ShortLink

These rules apply to every task in this workspace. Follow them strictly.

## 1. Project context
- Product: URL shortener (FastAPI + PostgreSQL + Redis, Jinja2/HTMX UI).
- Source of truth: `docs/PRD.md`, `docs/ARCHITECTURE.md`, `docs/WIREFRAMES.md`, `docs/MILESTONES.md`. Read the relevant ones before starting. If code and docs disagree, stop and ask me.

## 2. Workflow
- Work on **one milestone at a time**, exactly as defined in `docs/MILESTONES.md`. Do not implement future milestones or add unrequested features.
- **Plan first.** Before editing files, give a short plan: files to create/change, approach, risks. Wait for my approval.
- Keep changes small and focused. Prefer several small commits over one huge change.
- After changes, run: `ruff check .`, `ruff format --check .`, `pytest`. Report results honestly. Never claim tests passed without running them.
- If something is unclear or a requirement is missing, ask instead of guessing.
- Summarize at the end: what changed, what was tested, what was NOT tested, any follow-ups.

## 3. Tech stack (do not substitute without asking)
- Python 3.12, FastAPI (async), Pydantic v2, pydantic-settings
- SQLAlchemy 2.0 async + asyncpg, Alembic for **all** schema changes
- PostgreSQL 16, Redis 7 (redis-py asyncio)
- argon2 for password hashing, JWT in httpOnly cookie
- Jinja2 + HTMX + Tailwind (CDN). No SPA framework, no Node build step.
- pytest, pytest-asyncio, httpx, ruff
- Add a new dependency only when necessary, and tell me why.

## 4. Code structure and style
- Follow the folder layout in `docs/MILESTONES.md`.
- Layering: routes (thin) → services (business logic) → db/cache. No business logic in route handlers; the web UI and the API share the same services.
- Type hints everywhere; async I/O only on request paths (no blocking calls).
- Small functions, clear names, docstrings for public service functions. Comments explain *why*, not *what*.
- Use `ruff` defaults with line length 100. No unused code or commented-out blocks.
- Use structured errors: `{"error": {"code": "...", "message": "..."}}`.
- Use `datetime` with timezone (UTC) everywhere.

## 5. Performance rules (redirect path is sacred)
- `GET /{code}` must execute at most one atomic Redis Lua round trip (rate limit + cache lookup + conditional `XADD clicks`, with `url:{code}` taking precedence over `miss:{code}`), falling back to at most one indexed DB read on miss or Redis error, and return one `302` response (or `503` + `Retry-After` if PostgreSQL is unavailable).
- Never write to Postgres synchronously on the redirect path.
- Analytics or cache failures must never fail a redirect.
- Use `302`, not `301`.
- Register the catch-all `/{code}` router **last**.

## 6. Data integrity rules
- Code uniqueness is guaranteed by the DB unique index, not app checks. Handle `IntegrityError` and retry.
- Every mutation of a URL (disable, delete, expiry change) must invalidate its Redis cache key.
- Soft delete only. Never reuse a deleted code.
- Every endpoint that touches a URL checks ownership; return 404 (not 403) for other users' links.

## 7. Security rules
- **Never hardcode secrets, API keys, salts, or passwords.** Read from environment via `app/core/config.py`. Never print or log them.
- Never commit `.env`. Only `.env.example` (with placeholder values) is committed.
- Validate all input with Pydantic. Parameterized queries only (use the ORM; no string-built SQL).
- Never store raw IP addresses; use the salted hash.
- Never log passwords, tokens, cookies, or full request bodies.
- Don't disable security features (CSRF, rate limits, validation) to make a test pass.

## 8. Protected files / things not to touch
- Do not edit existing Alembic migrations that have been committed; create a new one.
- Do not modify `.env`, `.gitignore` (except to add entries), or `.agent/rules/*` unless I ask.
- Do not delete tests to make the suite pass.
- Do not run destructive commands (`rm -rf`, `docker system prune`, `DROP DATABASE`, `git reset --hard`, `git push --force`) without explicit approval.

## 9. Testing rules
- Every feature ships with tests: happy path, validation failure, auth/ownership failure, and edge cases.
- Tests must be deterministic and isolated (use a separate test database and flush Redis per test).
- Bug fix = first a failing test, then the fix.

## 10. Git rules
- Never push to `main` directly. Work on a branch named `m<N>-<short-name>` (e.g. `m2-create-redirect`).
- Commit messages: Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`, `chore:`).
- Do not commit generated artifacts, caches, or virtual environments.

## 11. Communication
- Be concise. Show diffs and commands run. Flag uncertainty and trade-offs explicitly.
