"""Optional Prometheus multiprocess metrics (no-op unless METRICS_ENABLED=true)."""

import os
import time
from typing import Any

from app.core.config import get_settings

REDIRECT_LATENCY_BUCKETS = (
    0.001,
    0.0025,
    0.005,
    0.0075,
    0.01,
    0.015,
    0.025,
    0.035,
    0.05,
    0.075,
    0.1,
    0.15,
    0.25,
    0.5,
    1.0,
)

_initialized = False
_metrics_enabled = False
_redirects_total: Any = None
_cache_events_total: Any = None
_redirect_duration_seconds: Any = None
_http_requests_total: Any = None
_db_pool_size: Any = None
_db_pool_checked_out: Any = None
_db_pool_overflow: Any = None
_redis_breaker_transitions_total: Any = None
_last_pool_update = 0.0


def _ensure_initialized() -> bool:
    global _initialized, _metrics_enabled
    global _redirects_total, _cache_events_total, _redirect_duration_seconds
    global _http_requests_total, _db_pool_size, _db_pool_checked_out, _db_pool_overflow
    global _redis_breaker_transitions_total

    if _initialized:
        return _metrics_enabled

    _initialized = True
    _metrics_enabled = get_settings().METRICS_ENABLED
    if not _metrics_enabled:
        return False

    from prometheus_client import Counter, Gauge, Histogram

    _redirects_total = Counter(
        "shortlink_redirects_total",
        "Total redirect handler outcomes.",
        labelnames=("outcome",),
    )
    _cache_events_total = Counter(
        "shortlink_redirect_cache_events_total",
        "Redirect cache lookup outcomes directly from the Redis Lua hot path.",
        labelnames=("result",),
    )
    _redirect_duration_seconds = Histogram(
        "shortlink_redirect_duration_seconds",
        "Server-side redirect processing duration in seconds.",
        labelnames=("path_type",),
        buckets=REDIRECT_LATENCY_BUCKETS,
    )
    _http_requests_total = Counter(
        "shortlink_http_requests_total",
        "HTTP requests handled by method and status code (no unbounded path labels).",
        labelnames=("method", "status_code"),
    )
    _db_pool_size = Gauge(
        "shortlink_db_pool_size",
        "Configured SQLAlchemy pool size summed across live workers.",
        multiprocess_mode="livesum",
    )
    _db_pool_checked_out = Gauge(
        "shortlink_db_pool_checked_out",
        "Checked-out SQLAlchemy connections summed across live workers.",
        multiprocess_mode="livesum",
    )
    _db_pool_overflow = Gauge(
        "shortlink_db_pool_overflow",
        "SQLAlchemy overflow connections summed across live workers.",
        multiprocess_mode="livesum",
    )
    _redis_breaker_transitions_total = Counter(
        "shortlink_redis_breaker_transitions_total",
        "Redis circuit breaker state transitions.",
        labelnames=("to_state",),
    )
    return True


def reset_metrics_cache_for_tests() -> None:
    """Reset initialization flag so unit tests can toggle METRICS_ENABLED."""
    global _initialized, _metrics_enabled, _last_pool_update
    _initialized = False
    _metrics_enabled = False
    _last_pool_update = 0.0


def record_cache_event(result: str) -> None:
    """Record a Lua hot-path cache outcome ('hit', 'miss', or 'error')."""
    if _ensure_initialized() and _cache_events_total is not None:
        _cache_events_total.labels(result=result).inc()


def record_redirect(outcome: str, path_type: str, duration_seconds: float) -> None:
    """Record redirect outcome counter and server-side latency histogram sample."""
    if not _ensure_initialized():
        return
    if _redirects_total is not None:
        _redirects_total.labels(outcome=outcome).inc()
    if _redirect_duration_seconds is not None:
        _redirect_duration_seconds.labels(path_type=path_type).observe(max(0.0, duration_seconds))


def record_http_request(method: str, status_code: int) -> None:
    """Record an HTTP response by method and numeric status code."""
    if _ensure_initialized() and _http_requests_total is not None:
        _http_requests_total.labels(method=method, status_code=str(status_code)).inc()


def record_redis_breaker_transition(to_state: str) -> None:
    """Record a Redis circuit breaker state transition."""
    if _ensure_initialized() and _redis_breaker_transitions_total is not None:
        _redis_breaker_transitions_total.labels(to_state=to_state).inc()


def update_db_pool_metrics(engine: Any, *, force: bool = False) -> None:
    """Refresh SQLAlchemy pool gauges at most every 2 seconds per worker process."""
    global _last_pool_update
    if not _ensure_initialized() or engine is None:
        return
    now = time.monotonic()
    if not force and now - _last_pool_update < 2.0:
        return
    _last_pool_update = now
    pool = getattr(getattr(engine, "sync_engine", None), "pool", None)
    if pool is None:
        return
    if hasattr(pool, "size") and _db_pool_size is not None:
        _db_pool_size.set(float(pool.size()))
    if hasattr(pool, "checkedout") and _db_pool_checked_out is not None:
        _db_pool_checked_out.set(float(pool.checkedout()))
    if hasattr(pool, "overflow") and _db_pool_overflow is not None:
        _db_pool_overflow.set(float(pool.overflow()))


def mark_metrics_process_dead() -> None:
    """Remove this worker's multiprocess gauge shards on clean shutdown."""
    if not _ensure_initialized():
        return
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        from prometheus_client import multiprocess

        multiprocess.mark_process_dead(os.getpid())
