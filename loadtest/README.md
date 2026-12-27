# ShortLink Load Test

Uses **Locust** (`--processes` multi-process load generator) with Zipf-distributed traffic (`s=1.2`) across 2,000 warmed short codes plus 2% unknown codes (`404` negative-cache path).

## Run

1. Start the stack with the load-test rate-limit override (raises `REDIRECT_RATE_LIMIT_PER_MIN` only for synthetic single-IP testing):
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.loadtest.yml up -d --build
   ```
2. Build the `test` image target (contains `locust` and `pytest-cov`):
   ```bash
   docker build --target test -t shortlink-test .
   ```
3. Seed 2,000 isolated links (prefix `lt_0000`–`lt_1999`, owned by disabled user `loadtest@shortlink.local`) and warm Redis:
   ```bash
   docker run --rm --network shortlink_default --env-file .env \
     -e DATABASE_URL="postgresql+asyncpg://shortlink:<pw>@postgres:5432/shortlink" \
     -e REDIS_URL="redis://redis:6379/0" \
     -v "$PWD/loadtest:/app/loadtest" \
     shortlink-test python loadtest/seed.py
   ```
4. Run Locust headless with multiple processes:
   ```bash
   # Unbounded throughput run
   docker run --rm --network shortlink_default \
     -v "$PWD/loadtest:/app/loadtest" \
     shortlink-test locust -f loadtest/locustfile.py \
       --headless --processes 4 -u 80 -r 20 -t 20s --host http://app:8000

   # Fixed-rate ~1,200 rps run (120 users * 10 rps; use -t 10m or -t 60m for sustained/soak)
   docker run --rm --network shortlink_default \
     -e LOADTEST_PER_USER_RPS=10 \
     -v "$PWD/loadtest:/app/loadtest" \
     shortlink-test locust -f loadtest/locustfile.py \
       --headless --processes 4 -u 120 -r 60 -t 10m --host http://app:8000
   ```
5. Verify Redis cache hit ratio, stream drain, and Postgres `click_count`:
   ```bash
   docker run --rm --network shortlink_default --env-file .env \
     -e DATABASE_URL="postgresql+asyncpg://shortlink:<pw>@postgres:5432/shortlink" \
     -e REDIS_URL="redis://redis:6379/0" \
     -v "$PWD/loadtest:/app/loadtest" \
     shortlink-test python loadtest/verify_after_run.py <base_clicks> <base_hits> <base_misses> <count_302>
   ```
6. Clean up synthetic load-test records from Postgres and Redis, then tear down the override and return to default `300/min/IP` rate limiting:
   ```bash
   docker run --rm --network shortlink_default --env-file .env \
     -e DATABASE_URL="postgresql+asyncpg://shortlink:<pw>@postgres:5432/shortlink" \
     -e REDIS_URL="redis://redis:6379/0" \
     -v "$PWD/loadtest:/app/loadtest" \
     shortlink-test python -m loadtest.cleanup
   docker compose up -d
   ```
