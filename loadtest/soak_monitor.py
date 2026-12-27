"""Sample Redis and Postgres metrics during load tests and aggregate Server-Timing histograms."""

import asyncio
import json
import sys
import time
from pathlib import Path

from redis.asyncio import Redis
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine_from_url, create_session_factory
from app.worker.analytics_worker import fetch_stream_health


def _percentile(bounds: list[float | None], counts: list[int], total: int, q: float) -> float:
    if total <= 0:
        return 0.0
    target = max(1, int((total * q) + 0.999999))
    seen = 0
    for bound, count in zip(bounds, counts, strict=True):
        seen += count
        if seen >= target:
            return float(bound) if bound is not None else -1.0
    return -1.0


def summarize_histograms(metrics_dir: str, tag: str) -> None:
    """Merge per-worker Server-Timing JSON histograms and print p50/p95/p99/max."""
    paths = sorted(Path(metrics_dir).glob(f"server_timing_{tag}_*.json"))
    if not paths:
        print(json.dumps({"error": f"No histogram files found for tag={tag}"}))
        sys.exit(1)

    merged: dict[str, dict[str, object]] = {}
    bounds: list[float | None] = []
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        bounds = data["bounds_ms"]
        for name, hist in data["histograms"].items():
            if name not in merged:
                merged[name] = {
                    "counts": [0] * len(bounds),
                    "count": 0,
                    "sum_ms": 0.0,
                    "max_ms": 0.0,
                }
            dst = merged[name]
            dst_counts = dst["counts"]
            assert isinstance(dst_counts, list)
            for idx, val in enumerate(hist["counts"]):
                dst_counts[idx] += int(val)
            dst["count"] = int(dst["count"]) + int(hist["count"])  # type: ignore[arg-type]
            dst["sum_ms"] = float(dst["sum_ms"]) + float(hist["sum_ms"])  # type: ignore[arg-type]
            dst["max_ms"] = max(float(dst["max_ms"]), float(hist["max_ms"]))  # type: ignore[arg-type]

    summary: dict[str, object] = {"workers": len(paths)}
    for name, hist in merged.items():
        total = int(hist["count"])  # type: ignore[arg-type]
        counts = hist["counts"]
        assert isinstance(counts, list)
        summary[name] = {
            "count": total,
            "avg_ms": round(float(hist["sum_ms"]) / total, 2) if total else 0.0,  # type: ignore[arg-type]
            "p50_ms": _percentile(bounds, counts, total, 0.50),
            "p95_ms": _percentile(bounds, counts, total, 0.95),
            "p99_ms": _percentile(bounds, counts, total, 0.99),
            "max_ms": round(float(hist["max_ms"]), 2),  # type: ignore[arg-type]
        }
    print(json.dumps(summary, indent=2))


def _append_sample(output: Path, sample: dict[str, object]) -> None:
    with output.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(sample) + "\n")


async def monitor_loop(interval_s: float, duration_s: float, out_path: str) -> None:
    """Poll Redis and Postgres stats every interval_s seconds and append JSONL snapshots."""
    settings = get_settings()
    engine = create_engine_from_url(settings.DATABASE_URL, pool_size=1, max_overflow=1)
    session_factory = create_session_factory(engine)
    redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)

    output = Path(out_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    prev_hits: int | None = None
    prev_misses: int | None = None

    try:
        while True:
            elapsed = time.monotonic() - start
            mem = await redis_client.info("memory")
            stats = await redis_client.info("stats")
            clients = await redis_client.info("clients")
            hits = int(stats.get("keyspace_hits", 0))
            misses = int(stats.get("keyspace_misses", 0))
            hit_ratio = None
            if prev_hits is not None and prev_misses is not None:
                dh = hits - prev_hits
                dm = misses - prev_misses
                hit_ratio = round(dh / (dh + dm), 4) if (dh + dm) > 0 else 0.0
            prev_hits, prev_misses = hits, misses

            stream_health = await fetch_stream_health(
                redis_client,
                lag_warn_threshold=settings.STREAM_LAG_WARN_THRESHOLD,
                pending_warn_threshold=settings.STREAM_PENDING_WARN_THRESHOLD,
            )

            async with session_factory() as session:
                pg_conns = int(
                    await session.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database()"
                        )
                    )
                    or 0
                )
                lt_clicks = int(
                    await session.scalar(
                        text(
                            "SELECT COALESCE(SUM(click_count), 0) FROM urls WHERE code LIKE 'lt_%'"
                        )
                    )
                    or 0
                )
                partition_count = int(
                    await session.scalar(
                        text(
                            "SELECT count(*) FROM pg_inherits "
                            "JOIN pg_class parent ON pg_inherits.inhparent = parent.oid "
                            "WHERE parent.relname = 'click_events'"
                        )
                    )
                    or 0
                )
                click_events_est = int(
                    await session.scalar(
                        text(
                            "SELECT COALESCE(SUM(pg_class.reltuples)::bigint, 0) FROM pg_class "
                            "JOIN pg_inherits ON pg_inherits.inhrelid = pg_class.oid "
                            "JOIN pg_class parent ON pg_inherits.inhparent = parent.oid "
                            "WHERE parent.relname = 'click_events'"
                        )
                    )
                    or 0
                )

            sample = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "elapsed_s": round(elapsed, 1),
                "redis_used_bytes": int(mem.get("used_memory", 0)),
                "redis_used_human": mem.get("used_memory_human"),
                "redis_connected_clients": int(clients.get("connected_clients", 0)),
                "redis_hit_ratio_interval": hit_ratio,
                "stream_xlen": stream_health["xlen"],
                "stream_pending": stream_health["pending"],
                "stream_lag": stream_health["lag"],
                "stream_consumers": stream_health["consumers"],
                "stream_lag_warn": stream_health["warn"],
                "pg_active_connections": pg_conns,
                "db_lt_clicks": lt_clicks,
                "click_events_est_rows": click_events_est,
                "click_events_partitions": partition_count,
            }
            await asyncio.to_thread(_append_sample, output, sample)

            if elapsed >= duration_s:
                break
            await asyncio.sleep(interval_s)
    finally:
        await redis_client.aclose()
        await engine.dispose()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "summarize":
        summarize_histograms(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 5 and sys.argv[1] == "monitor":
        asyncio.run(monitor_loop(float(sys.argv[2]), float(sys.argv[3]), sys.argv[4]))
    else:
        print(
            "Usage:\n"
            "  python -m loadtest.soak_monitor summarize <metrics_dir> <tag>\n"
            "  python -m loadtest.soak_monitor monitor <interval_s> <duration_s> <out_jsonl>"
        )
        sys.exit(2)
