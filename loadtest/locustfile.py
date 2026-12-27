"""Locust load test for GET /{code} with Zipf-style traffic and 2% unknown codes.

Supports optional fixed-rate pacing via LOADTEST_PER_USER_RPS (e.g. 120 users * 10 rps = 1,200 rps)
and constant-memory server-side latency histograms from Server-Timing headers when
LOADTEST_METRICS_DIR is set.
"""

import bisect
import json
import os
import random
import re
from pathlib import Path

from locust import HttpUser, between, constant_throughput, events, task

NUM_CODES = int(os.environ.get("LOADTEST_NUM_CODES", "2000"))
ZIPF_EXPONENT = float(os.environ.get("LOADTEST_ZIPF_S", "1.2"))
UNKNOWN_RATIO = float(os.environ.get("LOADTEST_UNKNOWN_RATIO", "0.02"))
PER_USER_RPS = float(os.environ.get("LOADTEST_PER_USER_RPS", "0"))
METRICS_DIR = os.environ.get("LOADTEST_METRICS_DIR", "")
METRICS_TAG = os.environ.get("LOADTEST_METRICS_TAG", "run")

_SERVER_TIMING_RE = re.compile(r"app;dur=([0-9]+(?:\.[0-9]+)?)")

# Fixed latency bucket upper bounds (ms) for constant-memory histograms over long soaks.
_BUCKET_BOUNDS_MS: list[float] = (
    [round(i * 0.1, 1) for i in range(1, 501)]  # 0.1..50.0 ms (0.1 ms steps)
    + [float(i) for i in range(51, 501)]  # 51..500 ms (1 ms steps)
    + [float(i) for i in range(510, 2001, 10)]  # 510..2000 ms (10 ms steps)
    + [float("inf")]
)


def _new_hist() -> dict[str, object]:
    return {"counts": [0] * len(_BUCKET_BOUNDS_MS), "count": 0, "sum_ms": 0.0, "max_ms": 0.0}


def _record_hist(hist: dict[str, object], value_ms: float) -> None:
    idx = bisect.bisect_left(_BUCKET_BOUNDS_MS, value_ms)
    counts = hist["counts"]
    assert isinstance(counts, list)
    counts[idx] += 1
    hist["count"] = int(hist["count"]) + 1  # type: ignore[arg-type]
    hist["sum_ms"] = float(hist["sum_ms"]) + value_ms  # type: ignore[arg-type]
    if value_ms > float(hist["max_ms"]):  # type: ignore[arg-type]
        hist["max_ms"] = value_ms


_SERVER_TIMING: dict[str, dict[str, object]] = {
    "GET /{code}": _new_hist(),
    "GET /{unknown}": _new_hist(),
}


def _capture_server_timing(name: str, header_value: str | None) -> None:
    if not METRICS_DIR or not header_value:
        return
    match = _SERVER_TIMING_RE.search(header_value)
    if match:
        _record_hist(_SERVER_TIMING[name], float(match.group(1)))


@events.quitting.add_listener
def _flush_server_timing(**_kwargs: object) -> None:
    if not METRICS_DIR:
        return
    hit_count = int(_SERVER_TIMING["GET /{code}"]["count"])  # type: ignore[arg-type]
    miss_count = int(_SERVER_TIMING["GET /{unknown}"]["count"])  # type: ignore[arg-type]
    if hit_count == 0 and miss_count == 0:
        return
    out_dir = Path(METRICS_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"server_timing_{METRICS_TAG}_{os.getpid()}.json"
    payload = {
        "bounds_ms": [b if b != float("inf") else None for b in _BUCKET_BOUNDS_MS],
        "histograms": _SERVER_TIMING,
    }
    out_path.write_text(json.dumps(payload), encoding="utf-8")


def _build_zipf_cdf(n: int, s: float) -> list[float]:
    weights = [1.0 / ((k + 1) ** s) for k in range(n)]
    total = sum(weights)
    cdf: list[float] = []
    acc = 0.0
    for weight in weights:
        acc += weight / total
        cdf.append(acc)
    cdf[-1] = 1.0
    return cdf


_ZIPF_CDF = _build_zipf_cdf(NUM_CODES, ZIPF_EXPONENT)


def _pick_hot_code() -> str:
    idx = bisect.bisect_left(_ZIPF_CDF, random.random())
    return f"lt_{min(idx, NUM_CODES - 1):04d}"


class RedirectUser(HttpUser):
    """Virtual visitor hitting ShortLink redirects without following external targets."""

    wait_time = constant_throughput(PER_USER_RPS) if PER_USER_RPS > 0 else between(0, 0)

    @task
    def visit_short_link(self) -> None:
        if random.random() < UNKNOWN_RATIO:
            code = f"lt_miss{random.randint(0, 50_000)}"
            with self.client.get(
                f"/{code}",
                name="GET /{unknown}",
                allow_redirects=False,
                catch_response=True,
            ) as resp:
                _capture_server_timing("GET /{unknown}", resp.headers.get("Server-Timing"))
                if resp.status_code == 404:
                    resp.success()
                else:
                    resp.failure(f"expected 404, got {resp.status_code}")
            return

        code = _pick_hot_code()
        with self.client.get(
            f"/{code}",
            name="GET /{code}",
            allow_redirects=False,
            catch_response=True,
        ) as resp:
            _capture_server_timing("GET /{code}", resp.headers.get("Server-Timing"))
            if resp.status_code == 302:
                resp.success()
            else:
                resp.failure(f"expected 302, got {resp.status_code}")
