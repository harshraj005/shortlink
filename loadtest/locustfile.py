"""Locust load test for GET /{code} with Zipf-style traffic and 2% unknown codes.

Supports optional fixed-rate pacing via LOADTEST_PER_USER_RPS (e.g. 120 users * 10 rps = 1,200 rps).
"""

import bisect
import os
import random

from locust import HttpUser, between, constant_throughput, task

NUM_CODES = int(os.environ.get("LOADTEST_NUM_CODES", "2000"))
ZIPF_EXPONENT = float(os.environ.get("LOADTEST_ZIPF_S", "1.2"))
UNKNOWN_RATIO = float(os.environ.get("LOADTEST_UNKNOWN_RATIO", "0.02"))
PER_USER_RPS = float(os.environ.get("LOADTEST_PER_USER_RPS", "0"))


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
            if resp.status_code == 302:
                resp.success()
            else:
                resp.failure(f"expected 302, got {resp.status_code}")
