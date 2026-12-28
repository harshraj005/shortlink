# Realistic Multi-Machine Load Testing Guide

When `k6` runs on the same machine as Nginx, FastAPI, Postgres, and Redis, all numbers are **host-contended lower bounds**. Use this guide to run `k6` from a **second machine or cloud VM over LAN** for uncontended measurements.

## 1. Topology & Prerequisites

- **Server host:** runs `docker-compose.yml` + `docker-compose.prod-like.yml` (+ `docker-compose.loadtest.yml` and `docker-compose.prod-like.loadtest.yml` only for single-IP synthetic tests). Only Nginx port `8080` is reachable from the LAN; Prometheus (`9090`) and Grafana (`3000`) stay bound to `127.0.0.1` (use SSH port-forwarding to view remotely).
- **Load generator host:** Linux VM or second laptop on the same LAN/VPC with `k6` (or Docker `grafana/k6`) installed.
- **Clock sync:** ensure both machines use NTP/chrony (`timedatectl status` → `System clock synchronized: yes`) so k6 and Prometheus timestamps align.
- **Power & thermal mode:** plug in AC power and set performance governor (`scaling_governor=performance`) on both hosts to prevent throttling.
- **Firewall:** allow inbound TCP `8080` on the server host from the load generator IP only (never expose `5432`, `6379`, `8000`, or `9100`).

## 2. Record Hardware & Environment on Both Hosts

Run and save the output before starting tests:

```bash
lscpu | grep -E "Model name|CPU\(s\)|Thread"
free -h
uname -r
docker --version
cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || true
cat /sys/class/power_supply/AC*/online /sys/class/power_supply/ADP*/online 2>/dev/null || true
ip -br addr
```

## 3. Seed Data on the Server Host

```bash
docker compose -f docker-compose.yml -f docker-compose.prod-like.yml \
  -f docker-compose.loadtest.yml -f docker-compose.prod-like.loadtest.yml up -d --build

docker run --rm --network shortlink_backend_net --env-file .env \
  -e LOADTEST_NUM_CODES=5000 -e REDIS_URL=redis://redis:6379/0 \
  -v "$PWD/loadtest:/app/loadtest" \
  shortlink-test sh -c '
    export DATABASE_URL="postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@postgres:5432/${POSTGRES_DB}"
    python loadtest/seed.py
  '
```

## 4. Run k6 Scenarios from the Load Generator Host

Replace `<SERVER_IP>` with the server host's LAN IP (never follow redirects; all scripts set `redirects: 0`):

```bash
# (a) Steady 1,200 rps for 10 min
k6 run -e BASE_URL=http://<SERVER_IP>:8080 loadtest/k6/steady_1200.js

# (b) Ramp to 5,000 rps
k6 run -e BASE_URL=http://<SERVER_IP>:8080 loadtest/k6/ramp_5000.js

# (c) Spike 1,200 -> 5,000 -> 1,200 rps
k6 run -e BASE_URL=http://<SERVER_IP>:8080 loadtest/k6/spike_1200_5000.js

# (d) Mixed workload (98% redirects, 1.5% creates, 0.5% logins/dashboard)
k6 run -e BASE_URL=http://<SERVER_IP>:8080 \
  -e MIXED_USERS_FILE=./mixed_users.json \
  -e LOADTEST_MIXED_PW="$LOADTEST_MIXED_PW" \
  loadtest/k6/mixed_workload.js
```

Note: always record `dropped_iterations` from k6 output. If `dropped_iterations > 0`, the load generator or server could not deliver the target arrival rate.

## 5. Server-Side Prometheus Queries

Query against `http://127.0.0.1:9090` (or SSH tunnel `ssh -L 9090:127.0.0.1:9090 -L 3000:127.0.0.1:3000 user@server`):

- Redirect RPS: `sum(rate(shortlink_redirects_total[1m]))`
- Server-side cache-hit p50/p95/p99 (ms):
  `1000 * histogram_quantile(0.99, sum by (le) (rate(shortlink_redirect_duration_seconds_bucket{path_type="hit"}[5m])))`
- Cache hit ratio (Lua):
  `sum(rate(shortlink_redirect_cache_events_total{result="hit"}[5m])) / sum(rate(shortlink_redirect_cache_events_total[5m]))`
- 5xx error rate:
  `sum(rate(shortlink_http_requests_total{status_code=~"5.."}[1m])) / sum(rate(shortlink_http_requests_total[1m]))`

## 6. Cleanup & Restore Defaults

```bash
docker run --rm --network shortlink_backend_net --env-file .env \
  -e REDIS_URL=redis://redis:6379/0 -v "$PWD/loadtest:/app/loadtest" \
  shortlink-test sh -c '
    export DATABASE_URL="postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@postgres:5432/${POSTGRES_DB}"
    python -m loadtest.cleanup
  '
docker compose -f docker-compose.yml -f docker-compose.prod-like.yml down
docker compose up -d
```

## 7. Results Template

| Field | Value |
|-------|-------|
| Date (UTC) | |
| Server CPU / RAM / Kernel / Power mode | |
| Load-gen CPU / RAM / Kernel / Network RTT | |
| App replicas × workers (CPU / RAM limit) | |
| Scenario & Duration | |
| Target RPS / Actual RPS / `dropped_iterations` | |
| Error rate | |
| Client-side p50 / p95 / p99 (ms) | |
| Server-side p50 / p95 / p99 (ms, Prometheus) | |
| Cache hit ratio (Lua) | |
| Peak stream lag / pending | |
| Verdict (`p99 < 50 ms`, target RPS) | Met / Not Met |
| Notes | |
