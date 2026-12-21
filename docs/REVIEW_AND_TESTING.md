# Review and Testing Guide

Treat the agent like a fast junior developer: productive, but verify everything.

## Per-milestone loop

1. **Plan review:** Does the plan touch only this milestone's files? Any new dependency? Any scope creep? Reject and re-prompt if so.
2. **Run it:** `docker compose up -d`, then run the app and `pytest`.
3. **Read the diff** (`git diff`), focusing on the high-risk areas below.
4. **Manually test** the acceptance criteria from `MILESTONES.md`.
5. **Commit and tag**, merge the PR, and start a fresh agent conversation.

## High-risk diff areas (read every line)

- Auth: password hashing, cookie flags, token expiry, error messages
- Anything that deletes or updates URLs: ownership check present? cache invalidated?
- SQL/ORM queries: user-controlled input, missing `user_id` filters
- Redirect path: no blocking calls, no DB writes, errors swallowed correctly
- Config: no secrets, no `DEBUG=True` defaults, no `allow_origins=["*"]` with credentials
- Dependencies: unexpected new packages, unpinned versions
- Tests: were any deleted, skipped or weakened to get a green run?

## Manual smoke test (after M5 onwards)

```bash
# register + login (stores cookie)
curl -c jar -X POST localhost:8000/api/v1/auth/register -H 'content-type: application/json' \
  -d '{"email":"a@test.dev","password":"CorrectHorse!42"}'
curl -c jar -b jar -X POST localhost:8000/api/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"a@test.dev","password":"CorrectHorse!42"}'

# create
curl -b jar -X POST localhost:8000/api/v1/urls -H 'content-type: application/json' \
  -d '{"long_url":"https://example.com/some/long/path","custom_alias":"demo"}'

# redirect (expect 302 + Location)
curl -i localhost:8000/demo

# disable, then expect 410
curl -b jar -X PATCH localhost:8000/api/v1/urls/demo -H 'content-type: application/json' -d '{"status":"disabled"}'
curl -i localhost:8000/demo
```

## Must-have test cases

| Area | Cases |
|------|-------|
| Create | valid URL; invalid scheme (`javascript:`, `ftp:`); >2048 chars; private IP; own-domain URL; duplicate alias → 409; reserved alias; bad alias chars |
| Redirect | active → 302; unknown → 404; expired → 410; disabled → 410; deleted → 410; cache hit and miss; Redis down |
| Ownership | user B cannot read/patch/delete user A's link (404) |
| Uniqueness | simulated collision triggers retry; 5 failures → clean 500/503 error |
| Auth | duplicate email; wrong password; missing cookie; expired token |
| Rate limits | 31st create in an hour → 429; 6th login in a minute → 429 |
| Analytics | N clicks → count N; worker restart safe; Redis down doesn't break redirect |
| Security | open-redirect-to-self loop blocked; XSS in URL display is escaped in templates |

## Failure drills (do these in M3, M6 and M9)

- `docker compose stop redis` → redirects still work (slower), creates still work.
- `docker compose stop worker` → redirects unaffected; restart worker → counts catch up.
- `docker compose restart postgres` → app recovers without a restart.

## Load test (M9)

Warm the cache with a few hundred codes, then run Locust/k6 against `GET /{code}` with `follow_redirects=False`. Record requests/sec and p50/p95/p99. Compare against the targets in `PRD.md` section 4.

## When the agent gets stuck or breaks things

- Stop it, `git restore .`, and re-prompt with a smaller scope.
- Paste the exact error and the failing test, not a paraphrase.
- If it loops 3 times on the same problem, start a new conversation with a fresh summary.
